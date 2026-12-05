# requires: WARM FETCH_WEIGHTS CACHED_WEIGHTS WEIGHTS_DIR PORT SERVED_MODEL READY_TIMEOUT_S ENGINE_STALL_S WEIGHTS_STALL_S WEIGHTS_MIN_PROGRESS_BYTES WEIGHTS_RESTARTS WEIGHTS_EXPECTED_BYTES WEIGHTS_ENGINE_ALLOWANCE_S WEIGHTS_MIN_BYTES_PER_S START_TIMEOUT_S SMI_TIMEOUT_S LOG_DIR STAGE_FILE ENGINE_ENV ENGINE_CMD ENGINE_PIDFILE PROC1_ENVIRON JOB_UID JOB_HOME SCAN_DIRS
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
# Nothing before the first token may wait forever: a weights step that stays stalled
# (under WEIGHTS_MIN_PROGRESS_BYTES in WEIGHTS_STALL_S) through WEIGHTS_RESTARTS restarts,
# an nvidia-smi call that does not answer within SMI_TIMEOUT_S, an engine with no output
# or a first completion with no answer for ENGINE_STALL_S, or the whole start passing
# START_TIMEOUT_S (the runner sets it to end before the pod's TTL) fails the start with
# the step's log tail. bb8c6d53 sat silent for an hour instead, until the TTL watchdog
# terminated the pod and took its logs with it. A download too slow to finish
# WEIGHTS_ENGINE_ALLOWANCE_S before START_TIMEOUT_S, or slower than the run's floor
# WEIGHTS_MIN_BYTES_PER_S (0: none), fails early, after one restart on the other
# transport, when WEIGHTS_EXPECTED_BYTES, its size, is known (wait_weights).

DOWNLOAD_PY='import os, sys, traceback
from importlib.metadata import PackageNotFoundError, version
def v(name):
    try:
        return version(name)
    except PackageNotFoundError:
        return "none"
def xet_read_timeout():
    try:
        import hf_xet
        return str(hf_xet.XetConfig().get("client.read_timeout"))
    except Exception:
        return "unknown"
def give_up(why):
    traceback.print_exc()
    print("loom: %s: not a transient error, no restart" % why, flush=True)
    sys.exit(3)
xet = os.environ.get("HF_HUB_DISABLE_XET", "unset")
print("loom: huggingface_hub %s, hf_xet %s, HF_HUB_DISABLE_XET=%s, hf_xet read timeout %s" % (v("huggingface_hub"), v("hf_xet"), xet, xet_read_timeout()), flush=True)
a = sys.argv[1:]
assert len(a) % 2 == 0, "repo/revision pairs"
try:
    from huggingface_hub import snapshot_download
except ImportError:
    give_up("no huggingface_hub")
try:
    for repo, rev in zip(a[::2], a[1::2]):
        snapshot_download(repo, revision=rev, ignore_patterns=["original/*", "*.pth", "*.gguf"])
except Exception as e:
    status = getattr(getattr(e, "response", None), "status_code", None)
    if status not in (401, 403, 404):
        raise
    give_up("HTTP %s" % status)'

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

# The running weights step: it runs in the background in its own session and process
# group (setsid), so a stall can kill all of it. DOWNLOAD_PY exits DOWNLOAD_FATAL_RC on
# an error no restart fixes: HTTP 401, 403 or 404 (a repo, revision or file missing or
# refused), or no huggingface_hub to import.
weights_pid=""
DOWNLOAD_FATAL_RC=3

# The bytes in the weights cache, written and allocated (`du -sb`, `du -sB1`), on stdout.
weights_bytes() {
  local written allocated
  written="$(du -sb "$WEIGHTS_DIR" 2>/dev/null | cut -f1)" || true
  allocated="$(du -sB1 "$WEIGHTS_DIR" 2>/dev/null | cut -f1)" || true
  echo "${written:-0} ${allocated:-0}"
}

# Kill the weights step's process group (the process alone, if it has no group of its own).
kill_weights() {
  kill -KILL -- "-$weights_pid" 2>/dev/null || kill -KILL "$weights_pid" 2>/dev/null || true
}

# The bytes of the FETCH_WEIGHTS repos in the weights cache, on stdout: their hub folders
# (complete blobs, which a restart keeps, and growing *.incomplete ones), written or
# allocated, whichever is more. Another repo's files (CACHED_WEIGHTS, a warm restart's
# earlier checkpoint) are not counted.
fetched_bytes() {
  local dirs=() d i written allocated
  for ((i = 0; i < ${#FETCH_WEIGHTS[@]}; i += 2)); do
    d="$WEIGHTS_DIR/hub/models--${FETCH_WEIGHTS[i]//\//--}"
    [ -d "$d" ] || continue
    case " ${dirs[*]-} " in *" $d "*) continue ;; esac
    dirs+=("$d")
  done
  if [ "${#dirs[@]}" -eq 0 ]; then
    echo 0
    return 0
  fi
  written="$(du -scb "${dirs[@]}" 2>/dev/null | tail -n 1 | cut -f1)" || true
  allocated="$(du -scB1 "${dirs[@]}" 2>/dev/null | tail -n 1 | cut -f1)" || true
  written=${written:-0} allocated=${allocated:-0}
  [ "$allocated" -le "$written" ] || written=$allocated
  echo "$written"
}

# How far the weights step is, for an error line: with $1 (the expected bytes) set, the
# fetched bytes against it, else the weights cache's size; and the rate since the epoch
# $2, from the cache's size then, written $3 and allocated $4.
weights_progress() {
  local expected="$1" t0="$2" w0="$3" a0="$4" w a grown el
  read -r w a <<<"$(weights_bytes)"
  grown=$((w - w0))
  [ $((a - a0)) -le "$grown" ] || grown=$((a - a0))
  [ "$grown" -ge 0 ] || grown=0
  el=$(($(date +%s) - t0))
  [ "$el" -ge 1 ] || el=1
  if [ "$expected" -gt 0 ]; then
    echo "$(fetched_bytes) of $expected bytes done, $((grown / el)) B/s over the last ${el}s"
  else
    echo "$w bytes in the weights cache, $((grown / el)) B/s over the last ${el}s"
  fi
}

# Run the weights step $1 (its name in errors), started by the function $2 (given the
# attempt: 0, then 1, 2, ... on restarts), restarting it up to $3 times when it stalls,
# fails or is too slow; return its last attempt's exit status. $4 is the size of the
# weights it fetches in bytes (the FETCH_WEIGHTS repos', from the registry), or 0 when
# unknown, which turns the too-slow check off; $5 is a floor rate in bytes per second
# for that check, or 0 for none. With progress bars off,
# huggingface_hub logs nothing while a large file downloads, so progress is bytes
# landing in the weights cache, where blobs grow as *.incomplete: bytes written or bytes
# allocated, whichever grew more. Written, because XFS reserves blocks far past a
# growing file's end, so allocation can stay flat for minutes while data lands;
# allocated, because a file sized up front grows only there. Log lines are not progress:
# a trickling download can keep logging retries. The step stalls when the cache has not
# grown by WEIGHTS_MIN_PROGRESS_BYTES within WEIGHTS_STALL_S, so a trickle is a stall
# (smoke run 3, 2026-12-04: stuck connections delivered 656 B/s, which counting any
# growth as progress let run until the deadline). A stall kills the step's process
# group, logs the bytes and rate to weights.log, removes the partial *.incomplete files
# (huggingface_hub resumes none after a kill: 1.x names each one per process, and the
# xet path rewrites a file from its start), and starts the step again on fresh
# connections. An attempt that exits non-zero is restarted the same way (hf_xet gives up
# after its own retries, and huggingface_hub's HTTP path gives up on a connection that
# delivers nothing after about 66 s, inside the stall window), after a pause of a
# twelfth of WEIGHTS_STALL_S (10 s on a pod), so a short outage that fails each attempt
# at once does not use up every restart; the pause counts against the next attempt's
# stall window. An exit with DOWNLOAD_FATAL_RC is not restarted.
#
# Too slow (smoke run 4, 2026-12-04: a steady 6 MB/s in EU-NL-1, well above the stall
# guard, took 46 min for Qwen3-8B; M4's 70B needs ~84-145 MB/s to fit its bootstrap):
# at the end of each WEIGHTS_STALL_S window of an attempt from its second on (so the
# first verdict comes two windows in, and a slow start, such as hf_xet's ramp-up, is
# never judged alone), the rate is the larger of the window's and the attempt's average,
# so a lull after a burst (xet) does not read as slow either. A window in which the cache
# shrank (XFS frees a finished file's preallocation; a file removed) gives no verdict,
# and the attempt's base moves down by the drop, so the bytes that landed before still
# count in its average. Bytes done are the fetched repos' (fetched_bytes: complete files
# from an earlier attempt, or already in the cache, count). The download is too slow
# when, at that rate, the bytes left need more than 5/4 of the time to the start's
# deadline less WEIGHTS_ENGINE_ALLOWANCE_S (kept for the engine's start after the
# weights), or when the rate is under the floor $5 (a run that has more to fetch and do
# after this start than its deadline shows sets one). The first time, it is killed and
# restarted as a stall is, so on the other transport (attempt parity) and fresh
# connections; that restart is one of the $3. Too slow again on any later attempt, with
# no restart left, or with under WEIGHTS_STALL_S to the deadline less the allowance (a
# restart, its partial files removed, could neither fetch them again in time nor be
# judged), the start fails at once with the measured and the needed rate and the bytes
# done and expected, instead of at the deadline.
#
# A stall, failure or too-slow verdict after the last restart, or the start's deadline
# passing (its error has the bytes and the rate), kills the step and fails the start
# with weights.log's tail.
wait_weights() {
  local what="$1" launch="$2" restarts="$3" expected="$4" floor="$5" attempt=0 seen now
  local el rc pause base_w base_a cur_w cur_a grown stalled late after="" slow_restarted=0
  local att_t att_w att_a win_t win_w win_a shrank rate win_rate done_b left avail slow why
  [ "$restarts" -eq 0 ] || after=" after $restarts restarts"
  late="$what not done within the start's ${START_TIMEOUT_S}s"
  "$launch" 0
  seen=$(date +%s)
  read -r base_w base_a <<<"$(weights_bytes)"
  att_t=$seen att_w=$base_w att_a=$base_a win_t=$seen win_w=$base_w win_a=$base_a
  while :; do
    now=$(date +%s)
    if ! kill -0 "$weights_pid" 2>/dev/null; then
      rc=0
      wait "$weights_pid" || rc=$?
      [ "$rc" -ne 0 ] || return 0
      if [ "$rc" -eq "$DOWNLOAD_FATAL_RC" ]; then
        echo "loom: $what failed (exit $rc); not restarted" >>"$LOG_DIR/weights.log"
        return "$rc"
      elif [ "$attempt" -ge "$restarts" ]; then
        echo "loom: $what failed (exit $rc); no restart left" >>"$LOG_DIR/weights.log"
        return "$rc"
      fi
      [ "$now" -lt "$start_deadline" ] \
        || fail_log "$late: $(weights_progress "$expected" "$att_t" "$att_w" "$att_a")" "$LOG_DIR/weights.log"
      attempt=$((attempt + 1))
      echo "loom: $what failed (exit $rc); restart $attempt of $restarts" >>"$LOG_DIR/weights.log"
      find "$WEIGHTS_DIR" -name '*.incomplete' -type f -delete 2>/dev/null || true
      pause=$((WEIGHTS_STALL_S / 12))
      [ "$pause" -le $((start_deadline - now)) ] || pause=$((start_deadline - now))
      [ "$pause" -le 0 ] || sleep "$pause"
      "$launch" "$attempt"
      seen=$now
      read -r base_w base_a <<<"$(weights_bytes)"
      att_t=$(date +%s) att_w=$base_w att_a=$base_a
      win_t=$att_t win_w=$base_w win_a=$base_a
      continue
    fi
    if [ "$now" -ge "$start_deadline" ]; then
      kill_weights
      fail_log "$late: $(weights_progress "$expected" "$att_t" "$att_w" "$att_a")" "$LOG_DIR/weights.log"
    fi
    read -r cur_w cur_a <<<"$(weights_bytes)"
    # A cache that shrank is measured from its new size.
    [ "$cur_w" -ge "$base_w" ] || base_w=$cur_w
    [ "$cur_a" -ge "$base_a" ] || base_a=$cur_a
    grown=$((cur_w - base_w))
    [ $((cur_a - base_a)) -le "$grown" ] || grown=$((cur_a - base_a))
    el=$((now - seen))
    if [ "$grown" -ge "$WEIGHTS_MIN_PROGRESS_BYTES" ]; then
      base_w=$cur_w base_a=$cur_a seen=$now
    elif [ "$el" -ge "$WEIGHTS_STALL_S" ]; then
      kill_weights
      stalled="loom: $what stalled: $grown bytes in ${el}s ($((grown / el)) B/s), $cur_w bytes in the weights cache"
      if [ "$attempt" -ge "$restarts" ]; then
        echo "$stalled; no restart left" >>"$LOG_DIR/weights.log"
        fail_log "$what stalled: under $WEIGHTS_MIN_PROGRESS_BYTES bytes in ${WEIGHTS_STALL_S}s$after" "$LOG_DIR/weights.log"
      fi
      attempt=$((attempt + 1))
      echo "$stalled; restart $attempt of $restarts" >>"$LOG_DIR/weights.log"
      find "$WEIGHTS_DIR" -name '*.incomplete' -type f -delete 2>/dev/null || true
      "$launch" "$attempt"
      seen=$(date +%s)
      read -r base_w base_a <<<"$(weights_bytes)"
      att_t=$seen att_w=$base_w att_a=$base_a win_t=$seen win_w=$base_w win_a=$base_a
      sleep 1
      continue
    fi
    if [ "$expected" -gt 0 ] && [ $((now - win_t)) -ge "$WEIGHTS_STALL_S" ]; then
      shrank=0
      if [ "$cur_w" -lt "$win_w" ]; then
        att_w=$((att_w - (win_w - cur_w))) shrank=1
      fi
      if [ "$cur_a" -lt "$win_a" ]; then
        att_a=$((att_a - (win_a - cur_a))) shrank=1
      fi
      if [ "$shrank" -eq 0 ] && [ $((now - att_t)) -ge $((2 * WEIGHTS_STALL_S)) ]; then
        win_rate=$((cur_w - win_w))
        [ $((cur_a - win_a)) -le "$win_rate" ] || win_rate=$((cur_a - win_a))
        win_rate=$((win_rate / (now - win_t)))
        rate=$((cur_w - att_w))
        [ $((cur_a - att_a)) -le "$rate" ] || rate=$((cur_a - att_a))
        rate=$((rate / (now - att_t)))
        [ "$win_rate" -le "$rate" ] || rate=$win_rate
        done_b=$(fetched_bytes)
        left=$((expected - done_b))
        avail=$((start_deadline - now - WEIGHTS_ENGINE_ALLOWANCE_S))
        slow=""
        if [ "$left" -le 0 ]; then
          :
        elif [ "$avail" -le 0 ]; then
          slow="$rate B/s, with under ${WEIGHTS_ENGINE_ALLOWANCE_S}s left before the start's deadline"
        elif [ $((rate * avail * 5)) -lt $((left * 4)) ]; then
          slow="$rate B/s, needs $(((left + avail - 1) / avail)) B/s to finish ${WEIGHTS_ENGINE_ALLOWANCE_S}s before the start's deadline"
        elif [ "$rate" -lt "$floor" ]; then
          slow="$rate B/s, under the run's floor of $floor B/s"
        fi
        if [ -n "$slow" ]; then
          kill_weights
          slow="$slow; $done_b of $expected bytes done"
          why=""
          if [ "$slow_restarted" -eq 1 ]; then
            why="after a too-slow restart"
          elif [ "$attempt" -ge "$restarts" ]; then
            why="no restart left"
          elif [ "$avail" -lt "$WEIGHTS_STALL_S" ]; then
            why="too late for a restart"
          fi
          if [ -n "$why" ]; then
            echo "loom: $what too slow: $slow; $why" >>"$LOG_DIR/weights.log"
            fail_log "$what too slow: $slow; $why" "$LOG_DIR/weights.log"
          fi
          attempt=$((attempt + 1))
          slow_restarted=1
          echo "loom: $what too slow: $slow; restart $attempt of $restarts" >>"$LOG_DIR/weights.log"
          find "$WEIGHTS_DIR" -name '*.incomplete' -type f -delete 2>/dev/null || true
          "$launch" "$attempt"
          seen=$(date +%s)
          read -r base_w base_a <<<"$(weights_bytes)"
          att_t=$seen att_w=$base_w att_a=$base_a win_t=$seen win_w=$base_w win_a=$base_a
          sleep 1
          continue
        fi
      fi
      win_t=$now win_w=$cur_w win_a=$cur_a
    fi
    sleep 1
  done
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

# The weights step's launchers (wait_weights). The offline check of CACHED_WEIGHTS
# ignores the attempt: it is never restarted.
check_cached_weights() {
  HF_HOME="$WEIGHTS_DIR" HF_HUB_OFFLINE=1 HF_HUB_DISABLE_PROGRESS_BARS=1 \
    setsid "$image_python" -c "$DOWNLOAD_PY" "${CACHED_WEIGHTS[@]}" >>"$LOG_DIR/weights.log" 2>&1 </dev/null &
  weights_pid=$!
}

# The download of FETCH_WEIGHTS, attempt $1. The token is read from PID 1 for each
# attempt and lives only in this shell variable and the download's environment; it is
# never exported, written to disk, logged, or given to the engine. Attempts alternate
# huggingface_hub's two transports: the first (and every even attempt) the image's
# default, xet for xet-backed repos; each odd one the plain HTTP path
# (HF_HUB_DISABLE_XET=1). A fault in one transport is retried on the other, and neither
# is the only one left: the HTTP path refuses a file over 50 GB (huggingface_hub 1.x) and
# its speed on a pod is unmeasured. Each transport notices a dead connection itself well
# inside WEIGHTS_STALL_S and retries it in-process, keeping its progress: the HTTP path
# reads with a 10 s timeout (HF_HUB_DOWNLOAD_TIMEOUT's default), and hf_xet with 30 s
# (HF_XET_CLIENT_READ_TIMEOUT; its default, 300 s, would let the stall guard kill every
# xet attempt on a dead connection before hf_xet retried it). hf_xet ignores the value
# without its unit ("30"); weights.log's first line shows the timeout it took.
fetch_weights() {
  local tok no_xet=()
  [ $(($1 % 2)) -eq 0 ] || no_xet=(HF_HUB_DISABLE_XET=1)
  tok="$(proc1_value HF_TOKEN)"
  HF_TOKEN="$tok" HF_HOME="$WEIGHTS_DIR" HF_HUB_DISABLE_PROGRESS_BARS=1 \
    HF_XET_CLIENT_READ_TIMEOUT=30s \
    setsid env ${no_xet[@]+"${no_xet[@]}"} "$image_python" -c "$DOWNLOAD_PY" "${FETCH_WEIGHTS[@]}" \
    >>"$LOG_DIR/weights.log" 2>&1 </dev/null &
  weights_pid=$!
  tok=""
}

if [ "${#CACHED_WEIGHTS[@]}" -gt 0 ]; then
  wait_weights "cached weights check" check_cached_weights 0 0 0 \
    || fail_log "weights for ${CACHED_WEIGHTS[*]} are not cached" "$LOG_DIR/weights.log"
fi
if [ "${#FETCH_WEIGHTS[@]}" -gt 0 ]; then
  tok="$(proc1_value HF_TOKEN)"
  case "$tok" in
    *'{{'*) fail "the RunPod secret for HF_TOKEN was not substituted" ;;
  esac
  tok=""
  wait_weights "weight download" fetch_weights "$WEIGHTS_RESTARTS" \
    "$WEIGHTS_EXPECTED_BYTES" "$WEIGHTS_MIN_BYTES_PER_S" \
    || fail_log "weight download failed" "$LOG_DIR/weights.log"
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

