#!/usr/bin/env bash
set -euo pipefail
source config/env.local.sh
work=${FREECAD_WORK:-"$PWD/_work/freecad"}
[[ ! -e $work/recording ]] || { echo "Recording directory already exists: $work/recording" >&2; exit 1; }
mkdir -p "$work"
if [[ -z ${TEMPLATE_ID:-} ]]; then
    .venv/bin/python examples/freecad/run.py template snapweave-freecad:local | tee "$work/template.log"
    TEMPLATE_ID=$(tail -n1 "$work/template.log")
fi
echo "Recording from template $TEMPLATE_ID"
bash scripts/cube_run.sh record "$TEMPLATE_ID" "$@"
