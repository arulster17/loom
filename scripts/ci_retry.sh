# CI only (.github/workflows/ci.yml): run one fetch of something pinned by digest, by a
# fixed commit or by a signed checksum, up to 4 times, waiting 15, 30 and 45 s between
# tries, and exit with the last try's status. Use it only around such a fetch (a
# `docker pull` of a digest-pinned image, a `git fetch` of a fixed SHA, `tflint --init`
# of a version-pinned, signature-checked plugin), never around a test, a check or a whole
# job: a retried check would hide a real failure (plan R15).
#
# POSIX sh (it also runs under the tflint image's busybox sh):
#     sh scripts/ci_retry.sh <command> [args...]
set -u
if [ "$#" -eq 0 ]; then
  echo "ci_retry: usage: sh scripts/ci_retry.sh <command> [args...]" >&2
  exit 2
fi
attempts=4
n=1
while :; do
  "$@" && exit 0
  status=$?
  if [ "$n" -ge "$attempts" ]; then
    echo "ci_retry: failed $n times, last exit $status: $*" >&2
    exit "$status"
  fi
  delay=$((15 * n))
  echo "ci_retry: try $n of $attempts failed (exit $status): $*; retrying in ${delay} s" >&2
  sleep "$delay"
  n=$((n + 1))
done
