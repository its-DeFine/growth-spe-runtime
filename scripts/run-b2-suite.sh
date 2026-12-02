#!/usr/bin/env bash
set -euo pipefail
track=$(cd -- "$(dirname -- "$0")/.." && pwd)
shared=$(realpath "$track/../shared")
binary="$shared/bin/temporal"
printf '%s  %s\n' eb4f6ddaa41cadf58c7a77aa50c4bd932d6739fcef04ac76c7a679eaff2f5e6a "$binary" |
  sha256sum --check --status
umask 077
mkdir -p "$track/../report/b2-suite"
report=$(mktemp -d "$(realpath "$track/../report/b2-suite")/run.XXXXXX")
echo "Run output: $report"
exec podman unshare unshare --net --mount --propagation private env -u BASH_ENV bash --noprofile --norc -eu -c '
  ip link set lo up
  for directory in "$1" "$2"; do
    mount --bind "$directory" "$directory"
    mount -o remount,bind,ro "$directory"
  done
  exec env -i PATH=/usr/bin:/bin HOME="$3" LANG=C.UTF-8 PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH="$1" "$1/.sdk/bin/python" "$2/ab_b2_suite.py" \
    "$2" "$3" "$2/.venv/bin/python" "$4" "$5"
' bash "$shared" "$track" "$report" "$binary" "${1:-}"
