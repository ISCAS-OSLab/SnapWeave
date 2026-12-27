#!/usr/bin/env bash
set -euo pipefail

iterations="${1:-100}"
module_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
test_binary="$module_dir/snapweave_test"
refcnt_path=/sys/module/snapweave/refcnt

if [[ "$EUID" != 0 ]]; then
  echo "run as root (sudo $0 ${iterations})" >&2
  exit 1
fi

if [[ ! -x "$test_binary" ]]; then
  echo "missing $test_binary; run make first" >&2
  exit 1
fi
if [[ ! -r "$refcnt_path" ]]; then
  echo "snapweave is not loaded" >&2
  exit 1
fi

baseline="$(<"$refcnt_path")"
if [[ "$baseline" != 0 ]]; then
  echo "refusing to start: snapweave refcnt is $baseline, expected 0" >&2
  exit 1
fi

for ((i = 1; i <= iterations; i++)); do
  timeout --signal=KILL 15s "$test_binary" >/dev/null
  current="$(<"$refcnt_path")"
  if [[ "$current" != "$baseline" ]]; then
    echo "FAIL iteration $i: refcnt grew from $baseline to $current" >&2
    exit 1
  fi
done

stuck="$(ps -eo state=,comm= | awk -v binary="${test_binary##*/}" '$1 ~ /^D/ && $2 == binary {count++} END {print count + 0}')"
if [[ "$stuck" != 0 ]]; then
  echo "FAIL: found $stuck snapweave_test task(s) in D state" >&2
  exit 1
fi

echo "PASS: $iterations cold-fault mmap/unmap cycles; refcnt returned to $baseline"
