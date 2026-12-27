#!/usr/bin/env bash
set -euo pipefail
artifact_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
python_bin="${ARTIFACT_PYTHON:-python3}"
"$python_bin" -c 'import sys; assert sys.version_info >= (3,12), "Use Python >=3.12"'
if [[ ! -x "$artifact_root/.venv/bin/python" ]]; then
  "$python_bin" -m venv "$artifact_root/.venv"
fi
"$artifact_root/.venv/bin/python" -m pip install -e "$artifact_root/sdk/python"
echo "Ready: $artifact_root/.venv/bin/python"
