# requires: PROC1_ENVIRON
# Report the datacenter RunPod injected into this pod (PID 1's RUNPOD_DC_ID) as one
# `loom-sys data_center <id>` line, or no such line when it is not set. Runs as root over
# SSH before anything is downloaded: the provider checks it against the spec's
# data_center_ids when the API's dataCenterId is null. Only this one variable is read;
# no other value of PID 1's environment is printed, and a value that is not a plain id
# (letters, digits, dashes) is not printed either, so it counts as unknown.

dc=""
while IFS= read -r -d '' kv; do
  if [ "${kv%%=*}" = "RUNPOD_DC_ID" ]; then
    dc="${kv#*=}"
    break
  fi
done <"$PROC1_ENVIRON"
if [[ "$dc" =~ ^[A-Za-z0-9][A-Za-z0-9-]{0,63}$ ]]; then
  sysinfo data_center "$dc"
fi
echo "loom-placement-done"
