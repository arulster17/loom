# requires: WARM FETCH_WEIGHTS CACHED_WEIGHTS WEIGHTS_DIR PORT SERVED_MODEL READY_TIMEOUT_S ENGINE_STALL_S WEIGHTS_STALL_S WEIGHTS_MIN_PROGRESS_BYTES WEIGHTS_RESTARTS WEIGHTS_EXPECTED_BYTES WEIGHTS_ENGINE_ALLOWANCE_S WEIGHTS_MIN_BYTES_PER_S START_TIMEOUT_S SMI_TIMEOUT_S LOG_DIR STAGE_FILE ENGINE_ENV ENGINE_CMD ENGINE_PIDFILE PROC1_ENVIRON SCAN_DIRS ENGINE_UID PROXY_DIR SAMPLER_B64 PLUGIN_B64 JIT_WARMUP_RANKS WARMUP_B64 GUARD_B64
# The bench's start_engine for a serving pod: download the weights at their pinned
# revisions, start the engine bound to loopback as the unprivileged ENGINE_UID (made by
# serve_bootstrap), wait until it serves one token, and prove that uid can read neither
# PID 1's environment nor the proxy's secrets in PROXY_DIR. Runs as root over SSH,
# detached (`run_detached`); it carries no secrets. The served checkpoints are ungated,
# so the download uses no Hugging Face token, and the engine runs offline against it.
# FETCH_WEIGHTS / CACHED_WEIGHTS: flat repo revision pairs, as in the bench.
# SAMPLER_B64: pod_sampler.py's source in base64, the pod's 1 s sampler (GPU, the engine's
# metrics, its cgroup), started next to the engine (start_sampler); it never fails the start.
# WARMUP_B64 (part 2 of the Cause A fix): pod_warmup.py's source in base64, the traffic
# warm-up and compile probe run after the isolation checks (stages traffic_warm and
# compile_probe); a probe that sees a compile fails the start.
# GUARD_B64 (part 3 of the pod fix): pod_compile_guard.py's source in base64, the compile
# guard started once the pod is ready (start_compile_guard); it never fails the start.
# Nothing before the first token may wait forever (bench smoke bb8c6d53; PR #62 gives the
# bench's start_engine the same guards): a weights step that stays stalled (under
# WEIGHTS_MIN_PROGRESS_BYTES in WEIGHTS_STALL_S) through WEIGHTS_RESTARTS restarts, an
# nvidia-smi call that does not answer within SMI_TIMEOUT_S, an engine with no output or a
# first completion with no answer for ENGINE_STALL_S, or the whole start passing
# START_TIMEOUT_S (the manager sets it to end before its own bootstrap deadline) fails the
# start with the step's log tail, so the manager fails the pod with a reason instead of
# waiting out bootstrap_timeout_s. A download too slow to finish WEIGHTS_ENGINE_ALLOWANCE_S
# before START_TIMEOUT_S (WEIGHTS_EXPECTED_BYTES, its size, is known) fails early, after
# one restart on the other transport (wait_weights); WEIGHTS_MIN_BYTES_PER_S is the
# bench's floor for that check, 0 here: the start's deadline is the bootstrap's.
# Pod fix part 1: PLUGIN_B64 is the vLLM sampler warm-up plugin (scripts/vllm_plugin/, a
# gzip'd tar in base64), unpacked root-owned into PLUGIN_DIR and put first on the engine's
# PYTHONPATH; JIT_WARMUP_RANKS is how many engine ranks must report it in engine.log
# (tensor x pipeline parallel size), 0 for an engine that is not vLLM (no plugin).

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
# WEIGHTS_DIR's parent (/opt/loom) open to the engine uid, whatever made it first and
# with what umask (serve_bootstrap also sets it; `install -d` re-modes one that exists).
install -d -m 0755 -o root -g root "$(dirname "$WEIGHTS_DIR")"
mkdir -p "$LOG_DIR" "$WEIGHTS_DIR"
: >>"$LOG_DIR/weights.log"
# The engine's own writable home (compile and kernel caches), next to its pid file.
ENGINE_HOME="$(dirname "$ENGINE_PIDFILE")/engine-home"
install -d -m 0700 -o "$ENGINE_UID" -g "$ENGINE_UID" "$ENGINE_HOME"
# Root's own cwd stays root-owned: never ENGINE_HOME, which the engine uid can write (the
# weights step's `python3 -c` puts its cwd first on sys.path, so a module planted there
# would run as root). The engine gets ENGINE_HOME as its cwd from `env -C`, after setpriv
# has dropped root: the SSH session's (/root, 0700) is closed to it, and vLLM resolves
# the relative repo id (pathlib raises on EACCES) and its spawned workers chdir to it.
# Every path here is absolute.
cd /
# What the engine uid needs, checked as that uid before the download, so a directory
# mode problem fails the start in seconds, not after the paid download.
as_engine() {
  setpriv --reuid="$ENGINE_UID" --regid="$ENGINE_UID" --clear-groups --no-new-privs \
    env -i PATH=/usr/bin:/bin "$@"
}
as_engine test -x "$WEIGHTS_DIR" \
  || fail "the engine uid cannot reach $WEIGHTS_DIR (check its parents' modes)"
as_engine env -C "$ENGINE_HOME" test -w . \
  || fail "the engine uid cannot enter and write $ENGINE_HOME (env -C needs coreutils 8.28+)"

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

# nvidia-smi "$@" on stdout, or fail the start. On a broken GPU or driver nvidia-smi can
# block in the kernel, where neither timeout(1) nor SIGKILL ends it (and a command
# substitution reading its output would wait as long): it runs in the background into a
# file and is abandoned if it has not answered within SMI_TIMEOUT_S, or by the start's
# deadline when that comes first.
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

# Run "$@" as the engine uid with the engine's environment (set below).
engine_exec() {
  setpriv --reuid="$ENGINE_UID" --regid="$ENGINE_UID" --clear-groups --no-new-privs \
    env -i "${engine_env[@]}" "$@"
}

# The image's own Python, found on PID 1's PATH (this SSH session has sshd's default
# PATH, which may miss a venv the image puts on PATH).
image_python="$(PATH="$(proc1_value PATH)" && command -v python3)" || true
[ -n "$image_python" ] || fail "python3 is not on the image's PATH"

# The host's facts come first, so a start that fails or hangs still reports them. Each
# smi call is an assignment, so the first one that fails or hangs ends the start.
gpus="$(smi --query-gpu=name --format=csv,noheader | paste -sd, -)"
sysinfo gpus "$gpus"
gpu_count="$(smi --query-gpu=name --format=csv,noheader | grep -c .)"
sysinfo gpu_count "$gpu_count"
driver="$(smi --query-gpu=driver_version --format=csv,noheader | sed -n 1p)"
sysinfo driver_version "$driver"
cuda="$(smi | sed -n 's/.*CUDA Version: *\([0-9.]*\).*/\1/p' | head -n 1)"
sysinfo cuda_version "$cuda"
sysinfo kernel "$(uname -r)"
dc="$(proc1_value RUNPOD_DC_ID)"
[ -z "$dc" ] || sysinfo data_center "$dc"

if [ "$WARM" = 0 ]; then
  grep -q '^sshd_ready ' "$STAGE_FILE" || fail "pod start did not finish: lease watchdog state unknown"
  sed 's/^/loom-stage /' "$STAGE_FILE"
fi
[ $((${#FETCH_WEIGHTS[@]} + ${#CACHED_WEIGHTS[@]})) -gt 0 ] || fail "the launch names no weights"
# The engine's command, found on PID 1's PATH and runnable as the engine uid, with its
# `#!` interpreter when it is a script: checked before the paid download too.
engine_cmd_check='b="$(command -v "$1")" && [ -x "$b" ] || exit 1
l=""; IFS= read -r l <"$b" || [ -n "$l" ] || exit 0
case "$l" in "#!"*) set -- ${l#"#!"}; [ -x "$1" ] ;; esac'
setpriv --reuid="$ENGINE_UID" --regid="$ENGINE_UID" --clear-groups --no-new-privs \
  env -i PATH="$(proc1_value PATH)" /bin/sh -c "$engine_cmd_check" sh "${ENGINE_CMD[0]}" \
  </dev/null >/dev/null 2>&1 \
  || fail "the engine uid cannot run ${ENGINE_CMD[0]} or its interpreter (on PID 1's PATH)"

# --- pod fix part 1: the vLLM sampler warm-up plugin (loom_vllm_warmup), installed
# before the paid download: root-owned (the uid running this script), directories 0755,
# files 0644, so the engine uid can read it and write nothing in it. A directory the
# engine uid can create a file in fails the start (each is probed as that uid).
PLUGIN_DIR="$(dirname "$WEIGHTS_DIR")/vllm-plugin"
if [ "$JIT_WARMUP_RANKS" -gt 0 ]; then
  rm -rf "$PLUGIN_DIR"
  install -d -m 0755 -o root -g root "$PLUGIN_DIR"
  printf '%s' "$PLUGIN_B64" | base64 -d 2>/dev/null \
    | tar -xz -C "$PLUGIN_DIR" --no-same-owner --no-same-permissions 2>/dev/null \
    || fail "the sampler warm-up plugin (PLUGIN_B64) does not unpack"
  find "$PLUGIN_DIR" -type d -exec chmod 0755 {} + && find "$PLUGIN_DIR" -type f -exec chmod 0644 {} + \
    || fail "cannot set the modes of $PLUGIN_DIR"
  [ -f "$PLUGIN_DIR/loom_vllm_warmup/__init__.py" ] \
    && [ -f "$PLUGIN_DIR/loom_vllm_warmup-1.0.dist-info/entry_points.txt" ] \
    || fail "the sampler warm-up plugin (PLUGIN_B64) lacks its package or entry point"
  odd="$(find "$PLUGIN_DIR" \( \( ! -type d ! -type f \) -o ! -user "$(id -u)" \) -print -quit)"
  [ -z "$odd" ] || fail "$odd in $PLUGIN_DIR is not a plain file or directory owned by $(id -u)"
  as_engine test -r "$PLUGIN_DIR/loom_vllm_warmup/__init__.py" \
    || fail "the engine uid cannot read $PLUGIN_DIR (check its parents' modes)"
  while IFS= read -r d; do
    if as_engine touch "$d/.loom-write-probe" 2>/dev/null; then
      rm -f "$d/.loom-write-probe"
      fail "the engine uid can write $d"
    fi
  done < <(find "$PLUGIN_DIR" -type d)
fi

# The weights step's launchers (wait_weights). The offline check of CACHED_WEIGHTS
# ignores the attempt: it is never restarted. Root runs the image's Python here with its
# cwd at / (set above) and PYTHONSAFEPATH=1 (Python 3.11+; older ones ignore it), so
# nothing is imported from a directory another uid can write.
check_cached_weights() {
  PYTHONSAFEPATH=1 HF_HOME="$WEIGHTS_DIR" HF_HUB_OFFLINE=1 HF_HUB_DISABLE_PROGRESS_BARS=1 \
    setsid "$image_python" -c "$DOWNLOAD_PY" "${CACHED_WEIGHTS[@]}" >>"$LOG_DIR/weights.log" 2>&1 </dev/null &
  weights_pid=$!
}

# The download of FETCH_WEIGHTS, attempt $1 (no token: the served checkpoints are
# ungated). Attempts alternate huggingface_hub's two transports, as the bench's
# start_engine does (its fetch_weights says why): even attempts the image's default (xet),
# odd ones the plain HTTP path (HF_HUB_DISABLE_XET=1); and hf_xet reads with a 30 s
# timeout (HF_XET_CLIENT_READ_TIMEOUT, unit required; its default, 300 s, outlasts
# WEIGHTS_STALL_S), so it retries a dead connection itself before the stall guard fires.
fetch_weights() {
  local no_xet=()
  [ $(($1 % 2)) -eq 0 ] || no_xet=(HF_HUB_DISABLE_XET=1)
  PYTHONSAFEPATH=1 HF_HOME="$WEIGHTS_DIR" HF_HUB_DISABLE_PROGRESS_BARS=1 \
    HF_XET_CLIENT_READ_TIMEOUT=30s setsid env ${no_xet[@]+"${no_xet[@]}"} "$image_python" -c "$DOWNLOAD_PY" "${FETCH_WEIGHTS[@]}" \
    >>"$LOG_DIR/weights.log" 2>&1 </dev/null &
  weights_pid=$!
}

if [ "${#CACHED_WEIGHTS[@]}" -gt 0 ]; then
  wait_weights "cached weights check" check_cached_weights 0 0 0 \
    || fail_log "weights for ${CACHED_WEIGHTS[*]} are not cached" "$LOG_DIR/weights.log"
fi
if [ "${#FETCH_WEIGHTS[@]}" -gt 0 ]; then
  wait_weights "weight download" fetch_weights "$WEIGHTS_RESTARTS" \
    "$WEIGHTS_EXPECTED_BYTES" "$WEIGHTS_MIN_BYTES_PER_S" \
    || fail_log "weight download failed" "$LOG_DIR/weights.log"
fi
# Readable by the engine uid, whatever umask the download ran with.
chmod -R a+rX "$WEIGHTS_DIR"
stage weights_ready

# PID 1's environment (CUDA, PATH, LD_LIBRARY_PATH, ...) minus secrets and Loom's own
# variables, then the engine's home, offline HF settings and the launch's (validated) env.
engine_env=()
while IFS= read -r -d '' kv; do
  name="${kv%%=*}"
  case "$name" in
    HOME | HF_TOKEN | HUGGING_FACE_HUB_TOKEN | PUBLIC_KEY | RUNPOD_* | LOOM_* | AWS_*) continue ;;
  esac
  # Pod fix part 1: PID 1's PYTHONPATH goes after the plugin's directory (below).
  [ "$JIT_WARMUP_RANKS" -eq 0 ] || [ "$name" != PYTHONPATH ] || continue
  if printf '%s' "$name" | grep -Eq "$SECRET_NAME_RE"; then
    continue
  fi
  engine_env+=("$kv")
done <"$PROC1_ENVIRON"
engine_env+=("HOME=$ENGINE_HOME" "HF_HOME=$WEIGHTS_DIR" HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1)
# Pod fix part 1: the plugin's directory first on the engine's PYTHONPATH, then PID 1's.
if [ "$JIT_WARMUP_RANKS" -gt 0 ]; then
  proc1_pythonpath="$(proc1_value PYTHONPATH)"
  engine_env+=("PYTHONPATH=$PLUGIN_DIR${proc1_pythonpath:+:$proc1_pythonpath}")
  sysinfo engine_pythonpath "$PLUGIN_DIR${proc1_pythonpath:+:$proc1_pythonpath}"
fi
engine_env+=(${ENGINE_ENV[@]+"${ENGINE_ENV[@]}"})

if [ -f "$ENGINE_PIDFILE" ] && kill -0 "$(cat "$ENGINE_PIDFILE")" 2>/dev/null; then
  fail "an engine is already running (pid $(cat "$ENGINE_PIDFILE"))"
fi
# Pod fix part 1: as the engine uid, with the engine's environment, vLLM's entry point
# group must hold ours, resolving to PLUGIN_DIR (the names found are information). `-s`:
# no user site, as the engine has none under ENGINE_HOME.
PLUGIN_CHECK_PY='import importlib.util, os, sys
from importlib.metadata import entry_points
eps = entry_points(group="vllm.general_plugins")
print(",".join(sorted({e.name for e in eps})) or "none", flush=True)
ours = sorted(e.value for e in eps if e.name == "loom_sampler_warmup")
if ours != ["loom_vllm_warmup:register"]:
    sys.exit("entry point loom_sampler_warmup: found %r, wanted loom_vllm_warmup:register" % ours)
first = os.environ.get("PYTHONPATH", "").split(os.pathsep)[0]
spec = importlib.util.find_spec("loom_vllm_warmup")
origin = spec.origin if spec is not None else None
if origin is None or os.path.realpath(os.path.dirname(os.path.dirname(origin))) != os.path.realpath(first):
    sys.exit("loom_vllm_warmup resolves to %s, not under %s" % (origin, first))'
if [ "$JIT_WARMUP_RANKS" -gt 0 ]; then
  plugin_names="$(engine_exec "$image_python" -s -c "$PLUGIN_CHECK_PY" 2>"$LOG_DIR/plugin-check.log" </dev/null)" \
    || fail_log "the engine cannot see the sampler warm-up plugin" "$LOG_DIR/plugin-check.log"
  sysinfo vllm_plugins "$plugin_names"
fi
# Where this start's engine output begins in engine.log (appended across starts).
# LOG_DIR and engine.log are readable by the engine uid whatever umask this script runs
# under (run_detached's launch sets 077, which made them 0700 and 0600 root): the traffic
# warm-up, the compile probe and the compile guard read engine.log as that uid. It holds
# only the engine's own output, which that uid writes anyway.
install -d -m 0755 -o root -g root "$LOG_DIR"
: >>"$LOG_DIR/engine.log"
chmod 0644 "$LOG_DIR/engine.log"
engine_log_offset="$(wc -c <"$LOG_DIR/engine.log" | tr -d ' ')"
# Its own session and process group, so the whole tree can be signalled; its cwd is
# ENGINE_HOME, entered as the engine uid (`env -C`), root's stays /.
setsid setpriv --reuid="$ENGINE_UID" --regid="$ENGINE_UID" --clear-groups --no-new-privs \
  env -i -C "$ENGINE_HOME" "${engine_env[@]}" "${ENGINE_CMD[@]}" \
  >>"$LOG_DIR/engine.log" 2>&1 </dev/null &
engine_pid=$!
echo "$engine_pid" >"$ENGINE_PIDFILE"
stage engine_started

# The pod's 1 s sampler (pod_sampler.py; measurement only, M4 decision D2 of 2026-12-09):
# GPU clocks, temperature and throttle reasons from one long-running nvidia-smi loop, the
# engine's /metrics, its cgroup's cpu.stat and pressure, the engine's threads, and files
# written under the engine's home and /tmp (compile caches), one JSON line a second in
# $LOG_DIR/podstats/podstats.jsonl (bounded: about 2 x 32 MiB). It runs as the engine uid
# (it needs no secret, and that uid can read none), niced, in its own session, and exits
# when the engine does. Its directory is the engine uid's; its stderr goes to
# sampler.log, root's. Nothing here may fail or hold the start: every step is allowed to
# fail, and the start goes on (the line `loom-sys sampler` says what happened).
sampler_pid=""
start_sampler() {
  local dir="$LOG_DIR/podstats" prio=(nice -n 19) src
  # The engine uid passes through LOG_DIR to its own directory, whatever made LOG_DIR
  # first and with what umask (`install -d` re-modes one that exists; its files keep
  # their own modes).
  install -d -m 0755 -o root -g root "$LOG_DIR" 2>/dev/null || {
    sysinfo sampler "none: cannot open $LOG_DIR to the engine uid"
    return 0
  }
  install -d -m 0755 -o "$ENGINE_UID" -g "$ENGINE_UID" "$dir" 2>/dev/null || {
    sysinfo sampler "none: cannot make $dir"
    return 0
  }
  if ! src="$(printf '%s' "$SAMPLER_B64" | base64 -d 2>/dev/null)" || [ -z "$src" ]; then
    sysinfo sampler "none: SAMPLER_B64 does not decode"
    return 0
  fi
  if command -v ionice >/dev/null 2>&1; then prio+=(ionice -c 3 -t); fi
  # part 3 (pod fix): PID 1's RunPod facts for the sampler's start line, by an allow-list
  # of names that carry no secret (pod_sampler.POD_ENV_ALLOW; never RUNPOD_API_KEY).
  local pod_env=() name value
  for name in RUNPOD_DC_ID RUNPOD_POD_ID RUNPOD_POD_HOSTNAME RUNPOD_GPU_COUNT RUNPOD_CPU_COUNT; do
    value="$(proc1_value "$name")"
    [ -z "$value" ] || pod_env+=("$name=$value")
  done
  setsid "${prio[@]}" setpriv --reuid="$ENGINE_UID" --regid="$ENGINE_UID" --clear-groups \
    --no-new-privs env -i -C / PATH=/usr/bin:/bin ${pod_env[@]+"${pod_env[@]}"} \
    "$image_python" -I -c "$src" \
    --engine-pid "$engine_pid" --port "$PORT" --out "$dir" --watch "$ENGINE_HOME,/tmp" \
    >>"$LOG_DIR/sampler.log" 2>&1 </dev/null &
  sampler_pid=$!
  # part 3 (pod fix): the sampler's pid for SIGUSR1 (pause) and SIGUSR2 (resume); root's file.
  echo "$sampler_pid" >"$LOG_DIR/sampler.pid" 2>/dev/null || true
  sysinfo sampler "started $sampler_pid"
}
start_sampler || true

engine_fail() {
  tail -n 100 "$LOG_DIR/engine.log" >&2 || true
  fail "$1"
}

# Not healthy by the deadline, or no new engine output for ENGINE_STALL_S, fails the
# start: a hang fails fast instead of billing until the ready timeout. The start's own
# deadline bounds the wait too.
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

# --- pod fix part 1: the sampler warm-up plugin ran. vLLM puts `(EngineCore pid=N) ` or
# `(Worker_TP0 pid=N) ` before each engine line, so the markers match anywhere in a line.
# Since this start, engine.log must hold a `plugin loaded` line, and from
# JIT_WARMUP_RANKS distinct pids a `registered kernels=4` line with every per-kernel
# count and num_sm over 0, each followed by a `done` line with keys over 0. The plugin
# writes them before the engine serves (kernel_warmup runs in its start-up).
JIT_CHECK_AWK='function val(rest, name,    n, i, f) {
  n = split(rest, f, " ")
  for (i = 1; i <= n; i++) if (index(f[i], name "=") == 1) return substr(f[i], length(name) + 2)
  return ""
}
function pos(v) { return v ~ /^[0-9]+$/ && v + 0 > 0 }
function after(line, marker) { return substr(line, index(line, marker) + length(marker)) }
index($0, "loom-sampler-warmup plugin loaded ") { loaded++ }
index($0, "loom-sampler-warmup registered ") {
  rest = after($0, "loom-sampler-warmup registered ")
  pid = val(rest, "pid")
  ok = pos(pid) && val(rest, "kernels") == "4" && pos(val(rest, "keys")) && pos(val(rest, "num_sm"))
  n = split(val(rest, "per_kernel"), kv, ",")
  if (n != 4) ok = 0
  for (j = 1; j <= n; j++) if (split(kv[j], p, ":") != 2 || !pos(p[2])) ok = 0
  if (!ok) { bad = $0; next }
  reg[pid] = 1; sm[pid] = val(rest, "num_sm"); seqs[pid] = val(rest, "max_num_seqs")
}
index($0, "loom-sampler-warmup done ") {
  rest = after($0, "loom-sampler-warmup done ")
  pid = val(rest, "pid")
  if (pos(pid) && pos(val(rest, "keys")) && val(rest, "seconds") ~ /^[0-9]+(\.[0-9]+)?$/) {
    keys[pid] = val(rest, "keys"); secs[pid] = val(rest, "seconds")
  }
}
END {
  if (!loaded) { print "fail no \"loom-sampler-warmup plugin loaded\" line"; exit }
  if (bad != "") { print "fail a \"loom-sampler-warmup registered\" line without kernels=4 and counts over 0"; exit }
  n = 0
  for (q in reg) n++
  if (n < ranks) { printf "fail %d of %d ranks wrote a \"loom-sampler-warmup registered kernels=4\" line\n", n, ranks; exit }
  first = ""
  for (q in reg) {
    if (!(q in keys)) { printf "fail no \"loom-sampler-warmup done\" line with keys over 0 from pid %s\n", q; exit }
    if (first == "" || q + 0 < first + 0) first = q
  }
  print "ok", keys[first], secs[first], sm[first], (seqs[first] == "" ? "unknown" : seqs[first])
}'
if [ "$JIT_WARMUP_RANKS" -gt 0 ]; then
  jit="$(tail -c +"$((${engine_log_offset:-0} + 1))" "$LOG_DIR/engine.log" \
    | awk -v ranks="$JIT_WARMUP_RANKS" "$JIT_CHECK_AWK")" || jit="fail cannot read $LOG_DIR/engine.log"
  case "$jit" in
    "ok "*) ;;
    *) engine_fail "sampler warm-up plugin did not run: ${jit#fail }" ;;
  esac
  # Kept for later steps (the traffic warm-up's batch edges use the engine's SM count).
  read -r _ jit_keys jit_seconds jit_num_sm jit_max_num_seqs <<<"$jit"
  sysinfo jit_warmup "keys=$jit_keys seconds=$jit_seconds num_sm=$jit_num_sm max_num_seqs=$jit_max_num_seqs ranks=$JIT_WARMUP_RANKS"
  stage jit_warmup_checked
else
  sysinfo jit_warmup "none: not a vLLM engine"
fi

# The first completion gets ENGINE_STALL_S, or what is left of the start when that is
# shorter: an engine healthy just before the deadline that then never answers fails at
# the deadline with engine.log's tail.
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

# Engine isolation, checked on every engine start:
#   1. the engine uid cannot read PID 1's environment;
#   2. it can neither list PROXY_DIR nor read any file in it (certificate key, token);
#   3. its environment carries no secret names (names only are printed);
#   4. no secret value is written anywhere it could read (weights excluded).
if engine_exec cat "$PROC1_ENVIRON" >/dev/null 2>&1; then
  fail "the engine uid can read $PROC1_ENVIRON"
fi
if engine_exec ls "$PROXY_DIR" >/dev/null 2>&1; then
  fail "the engine uid can list $PROXY_DIR"
fi
for f in "$PROXY_DIR"/*; do
  [ -e "$f" ] || continue
  if engine_exec cat "$f" >/dev/null 2>&1; then
    fail "the engine uid can read $f"
  fi
done
leaked="$(engine_exec env | cut -d= -f1 | grep -E "^(HF_TOKEN|HUGGING_FACE_|RUNPOD_|PUBLIC_KEY|AWS_)|$SECRET_NAME_RE" || true)"
[ -z "$leaked" ] || fail "the engine environment carries secret names: $(echo "$leaked" | paste -sd, -)"
scan=()
for d in "${SCAN_DIRS[@]}"; do
  [ -d "$d" ] && scan+=("$d")
done
rp_value="$(proc1_value RUNPOD_API_KEY)"
if [ "${#scan[@]}" -gt 0 ] && [ "${#rp_value}" -ge 8 ]; then
  # The pattern arrives through a pipe (process substitution), never a file or argv.
  if grep -rlqF --exclude-dir="$(basename "$WEIGHTS_DIR")" -f <(printf '%s\n' "$rp_value") \
    "${scan[@]}" 2>/dev/null; then
    rp_value=""
    fail "a secret value is stored under ${scan[*]}"
  fi
fi
rp_value=""
sysinfo engine_isolation ok
# Information only (never fails the start): whether the sampler still runs now that the
# engine has served its first token (a sampler that died at once printed `started` too).
if [ -n "$sampler_pid" ]; then
  if kill -0 "$sampler_pid" 2>/dev/null; then
    sysinfo sampler_alive yes
  else
    sysinfo sampler_alive "no: exited (see $LOG_DIR/sampler.log)"
  fi
fi

# ---- part 2 of the Cause A fix (C10 FAIL of 2026-12-10): traffic warm-up, compile probe.
# pod_warmup.py (WARMUP_B64), as the engine uid, `python3 -I`, straight to the engine on
# loopback, after the isolation checks (a pod that fails them never spends the warm-up):
#   1. `warm`: the Gumbel mix beside a greedy stream (W1, each item's co-scheduling shown
#      or the start fails), the logprobs classes (W2), the other sampling fields the
#      gateway lets through (W3); it may compile; then stage traffic_warm;
#   2. `probe`: rounds of customer-like requests that must compile nothing (no new file
#      under ENGINE_HOME or /tmp but usage_stats.json, no compiler process in the
#      engine's session, no "during inference" JIT monitor line); then stage
#      compile_probe. Never retried: a compile in it fills the pod's cache, so a second
#      probe would pass by construction and hide the missed key.
# Its JSON records go to $LOG_DIR/warmup.jsonl (root's file: root appends the warm-up's
# stdout), its progress and errors to $LOG_DIR/warmup.log. Only its `loom-sys
# traffic_warm|compile_probe` lines reach this script's stdout. Both runs end by the
# start's deadline: the warm-up bounds itself by it, and `timeout` stops it there (TERM,
# then KILL 5 s later, inside the 15 s bootstrap.ENGINE_SCRIPT_OVERRUN_S allows).
# Exit codes: 2 a compile in the probe, 3 co-scheduling not shown, 4 an engine error,
# 5 the deadline, 6 the probe could not check, 124/137 stopped by `timeout`.
warmup_src="$(printf '%s' "$WARMUP_B64" | base64 -d 2>/dev/null)" || warmup_src=""
[ -n "$warmup_src" ] || fail "WARMUP_B64 does not decode"
: >>"$LOG_DIR/warmup.jsonl"
: >>"$LOG_DIR/warmup.log"
warmup_rc=0
warmup_reason=""
warmup_out="$LOG_DIR/warmup.err"
# Run pod_warmup.py's phase $1 (warm or probe); sets warmup_rc and warmup_reason.
run_warmup() {
  local left
  left=$((start_deadline - $(date +%s)))
  [ "$left" -ge 1 ] || engine_fail "traffic warm-up not done within the start's ${START_TIMEOUT_S}s"
  warmup_rc=0
  timeout -k 5 "$left" setpriv --reuid="$ENGINE_UID" --regid="$ENGINE_UID" --clear-groups \
    --no-new-privs env -i -C / PATH=/usr/bin:/bin "$image_python" -I -c "$warmup_src" "$1" \
    --port "$PORT" --model "$SERVED_MODEL" --engine-pid "$engine_pid" \
    --engine-log "$LOG_DIR/engine.log" --watch "$ENGINE_HOME,/tmp" \
    --deadline "$start_deadline" --stall-s "$ENGINE_STALL_S" \
    >>"$LOG_DIR/warmup.jsonl" 2>"$warmup_out" </dev/null || warmup_rc=$?
  cat "$warmup_out" >>"$LOG_DIR/warmup.log" 2>/dev/null || true
  grep -E "^loom-sys (traffic_warm|compile_probe) " "$warmup_out" || true
  warmup_reason="$(sed -n 's/^loom-warmup-error //p' "$warmup_out" | tail -n 1)"
  [ -n "$warmup_reason" ] || warmup_reason="no reason given (see $LOG_DIR/warmup.log)"
}
# Fail the start for phase $1's non-zero exit, with warmup.log's tail and engine.log's.
warmup_fail() {
  local what="traffic warm-up"
  [ "$1" = warm ] || what="compile probe"
  tail -n 20 "$LOG_DIR/warmup.log" >&2 || true
  case "$warmup_rc" in
    2) engine_fail "compile after warm-up: $warmup_reason" ;;
    3) engine_fail "$what could not show co-scheduling: $warmup_reason" ;;
    4) engine_fail "$what engine error: $warmup_reason" ;;
    5 | 124 | 137) engine_fail "$what not done within the start's ${START_TIMEOUT_S}s" ;;
    6) engine_fail "compile probe could not check: $warmup_reason" ;;
    *) engine_fail "$what failed (exit $warmup_rc): $warmup_reason" ;;
  esac
}
run_warmup warm
[ "$warmup_rc" -eq 0 ] || warmup_fail warm
stage traffic_warm
run_warmup probe
[ "$warmup_rc" -eq 0 ] || warmup_fail probe
grep -q '^loom-sys compile_probe clean ' "$warmup_out" \
  || engine_fail "compile probe exited 0 without a clean result"
stage compile_probe
# The compile guard's baseline, from the clean probe's own `loom-warmup-mark` line: files
# written since just before the probe's first look (the probe saw none but
# usage_stats.json) and engine.log from the probe's end, so nothing falls between the
# probe and the guard. Without the line the guard starts from its own start (its start
# record says which: `since`, `log_offset`).
guard_from=()
guard_mark="$(sed -n 's/^loom-warmup-mark since=\([0-9][0-9]*\.[0-9][0-9]*\) log_offset=\([0-9][0-9]*\)$/--since \1 --log-offset \2/p' "$warmup_out" | tail -n 1)"
[ -z "$guard_mark" ] || read -ra guard_from <<<"$guard_mark"
# ---- end of part 2.
# part 3 (pod fix, C10 FAIL of 2026-12-10, Cause A): the compile guard
# (pod_compile_guard.py; measurement only). Once the pod is ready (with part 2, after
# `stage compile_probe`: this block stays last), it watches for a compile after ready: a
# new file under the engine's home or /tmp, a compiler process in the engine's session, a
# JIT-monitor line in engine.log (it never scrapes the engine nor runs nvidia-smi: the
# stall sign is read from the sampler's lines). As the engine uid, niced, in its own
# session; it writes
# $LOG_DIR/compile-guard/compile-guard.jsonl (bounded: about 2 x 4 MiB) and exits when the
# engine does. Its stderr goes to compile-guard.log, root's. Nothing here may fail or hold
# the start (the line `loom-sys compile_guard` says what happened).
guard_pid=""
start_compile_guard() {
  local dir="$LOG_DIR/compile-guard" prio=(nice -n 19) src
  install -d -m 0755 -o "$ENGINE_UID" -g "$ENGINE_UID" "$dir" 2>/dev/null || {
    sysinfo compile_guard "none: cannot make $dir"
    return 0
  }
  if ! src="$(printf '%s' "$GUARD_B64" | base64 -d 2>/dev/null)" || [ -z "$src" ]; then
    sysinfo compile_guard "none: GUARD_B64 does not decode"
    return 0
  fi
  if command -v ionice >/dev/null 2>&1; then prio+=(ionice -c 3 -t); fi
  setsid "${prio[@]}" setpriv --reuid="$ENGINE_UID" --regid="$ENGINE_UID" --clear-groups \
    --no-new-privs env -i -C / PATH=/usr/bin:/bin "$image_python" -I -c "$src" \
    --log "$LOG_DIR/engine.log" --engine-pid "$engine_pid" --out "$dir" \
    --watch "$ENGINE_HOME,/tmp" ${guard_from[@]+"${guard_from[@]}"} \
    >>"$LOG_DIR/compile-guard.log" 2>&1 </dev/null &
  guard_pid=$!
  sysinfo compile_guard "started $guard_pid"
}
start_compile_guard || true
