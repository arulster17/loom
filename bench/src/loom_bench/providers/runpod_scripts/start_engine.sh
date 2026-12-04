# requires: WARM FETCH_WEIGHTS CACHED_WEIGHTS WEIGHTS_DIR PORT SERVED_MODEL READY_TIMEOUT_S ENGINE_STALL_S START_TIMEOUT_S SMI_TIMEOUT_S LOG_DIR STAGE_FILE ENGINE_ENV ENGINE_CMD ENGINE_PIDFILE PROC1_ENVIRON JOB_UID JOB_HOME SCAN_DIRS
# Download the weights this pod does not hold yet at their pinned revisions, start the
# engine as a process in this container (RunPod has no Docker in the pod) bound to
# loopback, wait until it serves one token, and prove the job user is isolated from
# secrets. Runs as root over SSH. The engine runs as root too (accepted for now), with
# PID 1's environment minus every secret, and offline against the downloaded cache.
# The engine loads every checkpoint in FETCH_WEIGHTS + CACHED_WEIGHTS (the model and any
# speculative draft), each as flat repo revision pairs. FETCH_WEIGHTS: downloaded now, with
# the HF token (every one on a cold start; on a warm restart those no earlier start on this
# pod downloaded, e.g. the FP8 checkpoint after its BF16 baseline). CACHED_WEIGHTS: already
# downloaded by an earlier start on this pod, checked offline (loom_bench.providers.weights).
# Nothing before the first token may wait forever: a weights step with no progress for
# ENGINE_STALL_S, an nvidia-smi call that does not answer within SMI_TIMEOUT_S, a first
# completion with no answer for ENGINE_STALL_S, or the whole start passing
# START_TIMEOUT_S (the runner sets it to end before the pod's TTL) fails the start with
# the step's log tail. bb8c6d53 sat silent for an hour instead, until the TTL watchdog
# terminated the pod and took its logs with it.

DOWNLOAD_PY='import sys
from huggingface_hub import snapshot_download
a = sys.argv[1:]
assert len(a) % 2 == 0, "repo/revision pairs"
for repo, rev in zip(a[::2], a[1::2]):
    snapshot_download(repo, revision=rev, ignore_patterns=["original/*", "*.pth", "*.gguf"])'

# Environment variable names that never reach the engine.
SECRET_NAME_RE='TOKEN|SECRET|PASSWORD|CREDENTIAL|(^|_)KEY($|_)'

start_deadline=$(($(date +%s) + START_TIMEOUT_S))
mkdir -p "$LOG_DIR" "$WEIGHTS_DIR"
: >>"$LOG_DIR/weights.log"

# nvidia-smi "$@" on stdout, or fail the start. On a broken GPU or driver nvidia-smi can
# block in the kernel, where neither timeout(1) nor SIGKILL ends it (and a command
# substitution reading its output would wait as long): it runs in the background into a
# file and is abandoned if it has not answered within SMI_TIMEOUT_S, or by the start's
# deadline when that comes first (a start the pod's TTL leaves short).
smi() {
  local out="$LOG_DIR/nvidia-smi.out" pid i wait_s late
  wait_s=$((start_deadline - $(date +%s)))
  late="not done within the start's ${START_TIMEOUT_S}s"
  if [ "$wait_s" -ge "$SMI_TIMEOUT_S" ]; then
    wait_s=$SMI_TIMEOUT_S
    late="did not answer within ${SMI_TIMEOUT_S}s: the GPU or its driver is hung"
  fi
  nvidia-smi "$@" >"$out" 2>"$LOG_DIR/nvidia-smi.log" </dev/null &
  pid=$!
  for ((i = 0; i < wait_s * 10; i++)); do
    kill -0 "$pid" 2>/dev/null || break
    sleep 0.1
  done
  if kill -0 "$pid" 2>/dev/null; then
    kill -KILL "$pid" 2>/dev/null || true
    fail "nvidia-smi $* $late"
  fi
  wait "$pid" || fail_log "nvidia-smi $* failed" "$LOG_DIR/nvidia-smi.log"
  cat "$out"
}

# Wait for the background weights step $1 (logging to weights.log) and return its exit
# status. With progress bars off, huggingface_hub logs nothing while a large file
# downloads, so progress is growth of weights.log or of the bytes in the weights cache (a
# download writes its blobs there as *.incomplete). Bytes, not blocks: XFS reserves blocks
# far past a growing file's end, so `du -k` can stay flat for minutes while data lands.
# No progress for ENGINE_STALL_S, or the start's deadline passing, kills the step and
# fails the start with weights.log's tail.
wait_weights() {
  local pid="$1" what="$2" seen now size last=""
  seen=$(date +%s)
  while kill -0 "$pid" 2>/dev/null; do
    now=$(date +%s)
    size="$(wc -c <"$LOG_DIR/weights.log") $(du -sb "$WEIGHTS_DIR" 2>/dev/null | cut -f1 || true)"
    if [ "$size" != "$last" ]; then
      last="$size"
      seen=$now
    elif [ $((now - seen)) -ge "$ENGINE_STALL_S" ]; then
      kill -KILL "$pid" 2>/dev/null || true
      fail_log "$what stalled: no progress for ${ENGINE_STALL_S}s (weights.log and the weights cache did not grow)" "$LOG_DIR/weights.log"
    fi
    if [ "$now" -ge "$start_deadline" ]; then
      kill -KILL "$pid" 2>/dev/null || true
      fail_log "$what not done within the start's ${START_TIMEOUT_S}s" "$LOG_DIR/weights.log"
    fi
    sleep 1
  done
  wait "$pid"
}

# The value of NAME in PID 1's environment, on stdout (captured, never echoed).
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

# The image's own Python, found on PID 1's PATH. This SSH session has sshd's default
# PATH, which misses a venv the image puts on PATH (SGLang's is /opt/sglang/bin), and
# only the image's Python has huggingface_hub.
image_python="$(PATH="$(proc1_value PATH)" && command -v python3)" || true
[ -n "$image_python" ] || fail "python3 is not on the image's PATH"

# The host's facts come first, so a start that fails or hangs still reports them
# (the provider records them in engine_start_failed). Each smi call is an assignment,
# so the first one that fails or hangs ends the start.
gpus="$(smi --query-gpu=name --format=csv,noheader | paste -sd, -)"
sysinfo gpus "$gpus"
gpu_count="$(smi --query-gpu=name --format=csv,noheader | grep -c .)"
sysinfo gpu_count "$gpu_count"
driver="$(smi --query-gpu=driver_version --format=csv,noheader | sed -n 1p)"
sysinfo driver_version "$driver"
cuda="$(smi | sed -n 's/.*CUDA Version: *\([0-9.]*\).*/\1/p' | head -n 1)"
sysinfo cuda_version "$cuda"
sysinfo kernel "$(uname -r)"
# GPU-to-GPU links from `nvidia-smi topo -m`, one row per GPU: GPU0:X,SYS;GPU1:SYS,X.
# SYS between GPUs means they sit on different CPU sockets (see the NCCL P2P note in
# docs/runbook-runpod.md).
topo="$(smi topo -m | sed 's/\x1b\[[0-9;]*m//g' | awk -v n="$gpu_count" '
  $1 ~ /^GPU[0-9]+$/ {
    row = $1 ":"; self = 0
    for (i = 2; i <= n + 1; i++) { row = row (i > 2 ? "," : "") $i; if ($i == "X") self = 1 }
    if (self) out = out (out ? ";" : "") row  # the header row has no X diagonal
  }
  END { print out }')"
[ -z "$topo" ] || sysinfo gpu_topology "$topo"
# RunPod injects the datacenter; the API's dataCenterId may be null ("assigned by scheduler").
dc="$(proc1_value RUNPOD_DC_ID)"
[ -z "$dc" ] || sysinfo data_center "$dc"
# Whether RunPod injected what the TTL watchdog needs (1/0 only, never the values).
pod_id_set=0; [ -z "$(proc1_value RUNPOD_POD_ID)" ] || pod_id_set=1
api_key_set=0; [ -z "$(proc1_value RUNPOD_API_KEY)" ] || api_key_set=1
sysinfo runpod_pod_id_set "$pod_id_set"
sysinfo runpod_api_key_set "$api_key_set"

if [ "$WARM" = 0 ]; then
  grep -q '^sshd_ready ' "$STAGE_FILE" || fail "pod start did not finish: TTL watchdog state unknown"
  sed 's/^/loom-stage /' "$STAGE_FILE"
fi
[ $((${#FETCH_WEIGHTS[@]} + ${#CACHED_WEIGHTS[@]})) -gt 0 ] || fail "the launch names no weights"
if [ "${#CACHED_WEIGHTS[@]}" -gt 0 ]; then
  HF_HOME="$WEIGHTS_DIR" HF_HUB_OFFLINE=1 HF_HUB_DISABLE_PROGRESS_BARS=1 \
    "$image_python" -c "$DOWNLOAD_PY" "${CACHED_WEIGHTS[@]}" >>"$LOG_DIR/weights.log" 2>&1 </dev/null &
  wait_weights $! "cached weights check" \
    || fail_log "weights for ${CACHED_WEIGHTS[*]} are not cached" "$LOG_DIR/weights.log"
fi
if [ "${#FETCH_WEIGHTS[@]}" -gt 0 ]; then
  # The token lives only in this shell variable and the download child's
  # environment; it is never exported, written to disk, logged, or given to the engine.
  tok="$(proc1_value HF_TOKEN)"
  case "$tok" in
    *'{{'*) fail "the RunPod secret for HF_TOKEN was not substituted" ;;
  esac
  HF_TOKEN="$tok" HF_HOME="$WEIGHTS_DIR" HF_HUB_DISABLE_PROGRESS_BARS=1 \
    "$image_python" -c "$DOWNLOAD_PY" "${FETCH_WEIGHTS[@]}" >>"$LOG_DIR/weights.log" 2>&1 </dev/null &
  tok=""
  wait_weights $! "weight download" || fail_log "weight download failed" "$LOG_DIR/weights.log"
fi
stage weights_ready

# PID 1's environment (CUDA, PATH, LD_LIBRARY_PATH, ...) minus secrets and Loom's
# own variables, then offline HF settings and the launch's (validated) env.
engine_env=()
while IFS= read -r -d '' kv; do
  name="${kv%%=*}"
  case "$name" in
    HF_TOKEN | HUGGING_FACE_HUB_TOKEN | PUBLIC_KEY | RUNPOD_* | LOOM_* | AWS_*) continue ;;
  esac
  if printf '%s' "$name" | grep -Eq "$SECRET_NAME_RE"; then
    continue
  fi
  engine_env+=("$kv")
done <"$PROC1_ENVIRON"
engine_env+=("HF_HOME=$WEIGHTS_DIR" HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1)
engine_env+=(${ENGINE_ENV[@]+"${ENGINE_ENV[@]}"})

if [ -f "$ENGINE_PIDFILE" ] && kill -0 "$(cat "$ENGINE_PIDFILE")" 2>/dev/null; then
  fail "an engine is already running (pid $(cat "$ENGINE_PIDFILE"))"
fi
# Its own session and process group, so stop_engine can signal the whole tree.
setsid env -i "${engine_env[@]}" "${ENGINE_CMD[@]}" >>"$LOG_DIR/engine.log" 2>&1 </dev/null &
engine_pid=$!
echo "$engine_pid" >"$ENGINE_PIDFILE"
stage engine_started

engine_fail() {
  tail -n 100 "$LOG_DIR/engine.log" >&2 || true
  fail "$1"
}

# Not healthy by the deadline, or no new engine output for ENGINE_STALL_S, fails the
# start: a hang (874110b6 sat silent after NCCL init) fails fast instead of billing
# until the ready timeout. The start's own deadline bounds the wait too.
deadline=$(($(date +%s) + READY_TIMEOUT_S))
late="engine not healthy after ${READY_TIMEOUT_S}s"
if [ "$deadline" -gt "$start_deadline" ]; then
  deadline=$start_deadline
  late="engine not healthy within the start's ${START_TIMEOUT_S}s"
fi
log_size=-1
last_output=$(date +%s)
until curl -fs --max-time 10 -o /dev/null "http://127.0.0.1:$PORT/health"; do
  kill -0 "$engine_pid" 2>/dev/null || engine_fail "engine process exited"
  now=$(date +%s)
  [ "$now" -lt "$deadline" ] || engine_fail "$late"
  size=$(wc -c <"$LOG_DIR/engine.log" 2>/dev/null | tr -d ' ')
  if [ "${size:-0}" != "$log_size" ]; then
    log_size="${size:-0}"
    last_output=$now
  elif [ $((now - last_output)) -ge "$ENGINE_STALL_S" ]; then
    engine_fail "engine stalled: no output for ${ENGINE_STALL_S}s before it was healthy"
  fi
  sleep 2
done
stage engine_healthy

# The first completion gets ENGINE_STALL_S, or what is left of the start when that is
# shorter: an engine healthy just before the deadline that then never answers fails at
# the deadline with engine.log's tail, before the runner's timeout ends it with none.
completion_s=$((start_deadline - $(date +%s)))
late="first completion not done within the start's ${START_TIMEOUT_S}s"
if [ "$completion_s" -ge "$ENGINE_STALL_S" ]; then
  completion_s=$ENGINE_STALL_S
  late="first completion did not answer within ${ENGINE_STALL_S}s"
fi
[ "$completion_s" -ge 1 ] || completion_s=1
completion_rc=0
curl -fsS --max-time "$completion_s" -o /dev/null -H 'Content-Type: application/json' \
  -d "{\"model\":\"$SERVED_MODEL\",\"prompt\":\"Hello\",\"max_tokens\":1}" \
  "http://127.0.0.1:$PORT/v1/completions" || completion_rc=$?
[ "$completion_rc" != 28 ] || engine_fail "$late" # 28: curl's --max-time ran out
[ "$completion_rc" = 0 ] || engine_fail "first completion failed"
stage first_token

# Job isolation, checked on every engine start and again before every job:
#   1. the job user cannot read PID 1's environment;
#   2. the environment a job gets carries no secret names (names only are printed);
#   3. no secret value is written anywhere a job could read (weights excluded).
assert_job_isolated
leaked="$(job_exec env | cut -d= -f1 | grep -E "^(HF_|HUGGING_FACE_|RUNPOD_|PUBLIC_KEY|AWS_)|$SECRET_NAME_RE" || true)"
[ -z "$leaked" ] || fail "job environment carries secret names: $(echo "$leaked" | paste -sd, -)"
scan=()
for d in "${SCAN_DIRS[@]}"; do
  [ -d "$d" ] && scan+=("$d")
done
hf_value="$(proc1_value HF_TOKEN)"
rp_value="$(proc1_value RUNPOD_API_KEY)"
if [ "${#scan[@]}" -gt 0 ] && { [ "${#hf_value}" -ge 8 ] || [ "${#rp_value}" -ge 8 ]; }; then
  # Patterns arrive through a pipe (process substitution), never a file or argv.
  if grep -rlqF --exclude-dir="$(basename "$WEIGHTS_DIR")" \
    -f <(for v in "$hf_value" "$rp_value"; do [ "${#v}" -ge 8 ] && printf '%s\n' "$v"; done) \
    "${scan[@]}" 2>/dev/null; then
    hf_value="" rp_value=""
    fail "a secret value is stored under ${scan[*]}"
  fi
fi
hf_value="" rp_value=""
sysinfo job_isolation ok

