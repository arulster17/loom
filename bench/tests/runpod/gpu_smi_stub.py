"""A stub `nvidia-smi` for the job scripts' GPU record (run_job.sh, aws_scripts and
runpod_scripts), answering each --query-gpu field by name like the real one.

Its environment steers it: STUB_SMI_REFUSE, space-separated field names it refuses
the way nvidia-smi does (the whole query fails, exit 2, for one unknown field);
STUB_SMI_LOOP_S, how long the sampler (-lms) runs after its one sample (default 30,
until killed, as the real one; 0: it exits at once).
"""

NVIDIA_SMI_STUB = r"""
q=""
for a in "$@"; do
  case "$a" in --query-gpu=*) q="${a#--query-gpu=}" ;; esac
done
if [ -z "$*" ]; then
  echo "| NVIDIA-SMI 580.159.03  Driver Version: 580.159.03  CUDA Version: 13.0 |"
  exit 0
fi
[ -n "$q" ] || { echo "no query fields" >&2; exit 2; }
for f in ${q//,/ }; do
  case " ${STUB_SMI_REFUSE-} " in
    *" $f "*) echo "Field \"$f\" is not a valid field to query." >&2; exit 2 ;;
  esac
done
val() {
  case "$1" in
    timestamp) echo "2026/10/06 07:05:00.000" ;;
    index) echo 0 ;;
    utilization.gpu) echo 97 ;;
    memory.used) echo 40000 ;;
    memory.total) echo 46068 ;;
    power.draw) echo 300.5 ;;
    clocks.current.sm | clocks.sm) echo 2520 ;;
    clocks.current.memory | clocks.mem) echo 9001 ;;
    temperature.gpu) echo 61 ;;
    clocks_event_reasons.active | clocks_throttle_reasons.active) echo 0x0000000000000004 ;;
    clocks_event_reasons.sw_power_cap | clocks_throttle_reasons.sw_power_cap) echo Active ;;
    uuid) echo GPU-00000000-1111-2222-3333-444444444444 ;;
    pci.bus_id) echo 00000000:01:00.0 ;;
    name) echo "NVIDIA L40S" ;;
    driver_version) echo 580.159.03 ;;
    power.limit | enforced.power.limit | power.default_limit | power.max_limit) echo 350.00 ;;
    power.min_limit) echo 100.00 ;;
    clocks.max.sm | clocks.max.streaming_multiprocessor) echo 2520 ;;
    clocks.max.memory | clocks.max.mem | clocks.applications.memory | clocks.applications.mem)
      echo 9001 ;;
    clocks.applications.graphics | clocks.applications.gr) echo 2235 ;;
    ecc.mode.current) echo Disabled ;;
    *) echo "[N/A]" ;;
  esac
}
line=""
for f in ${q//,/ }; do
  line="${line:+$line, }$(val "$f")"
done
echo "$line"
case "$*" in
  *-lms*) [ "${STUB_SMI_LOOP_S:-30}" = 0 ] || exec sleep "${STUB_SMI_LOOP_S:-30}" ;;
esac
exit 0
"""
