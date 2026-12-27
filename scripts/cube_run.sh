#!/usr/bin/env bash
# Keep reboots, host installation, and experiments separate and explicit.
set -euo pipefail
cd "$(dirname "$0")/.."
usage() {
    cat <<'HELP'
Run on a dedicated Cube host. See INSTALL.md for prerequisites and reboot steps.
  bash scripts/cube_run.sh kernel                  Build the host kernel and module
  bash scripts/cube_run.sh bundle                  Prepare Cube and build the bundle
  bash scripts/cube_run.sh install --execute       Install the configured bundle and smoke-test it
  bash scripts/cube_run.sh verify [--temporary-swap]  Run host checks on an idle system
  bash scripts/cube_run.sh record TEMPLATE_ID [--fast]  Record FreeCAD from the prepared assets
  bash scripts/cube_run.sh measure                 Measure memory and PFNs across three cold-cache runs
HELP
}
die() { echo "$*" >&2; exit 1; }
stage=${1:---help}
if (( $# )); then shift; fi
cube=${CUBE_SOURCE_DIR:-"$PWD/_work/CubeSandbox"}
deploy="$cube/deploy/one-click"
bundle="$deploy/dist/cube-sandbox-one-click-snapweave"
python="$PWD/.venv/bin/python"
work=${FREECAD_WORK:-"$PWD/_work/freecad"}
case "$stage" in
    -h|--help) usage; exit 0 ;;
    kernel|bundle|measure) (( $# == 0 )) || die "Unexpected arguments to $stage" ;;
    install) [[ $# == 1 && $1 == --execute ]] || die 'Configure the bundle .env first, then use install --execute.' ;;
    verify) [[ $# == 0 || ( $# == 1 && $1 == --temporary-swap ) ]] || die 'Expected verify [--temporary-swap]' ;;
    record) [[ $# -ge 1 && -n $1 && $1 != -* && ( $# == 1 || ( $# == 2 && $2 == --fast ) ) ]] || die 'Expected record TEMPLATE_ID [--fast]'  ;;
    *) usage >&2; exit 2 ;;
esac
case "$stage" in
    kernel)
        bash scripts/kernel_input.sh _work/kernel-input
        bash scripts/build_lineage_patch.sh --image
        echo 'Follow INSTALL.md to install and boot the new kernel.'
        ;;
    bundle)
        [[ ! -e "$bundle/.env" ]] || die "Back up and move $bundle/.env before rebuilding. Cube replaces the bundle directory."
        if [[ ! -e $cube ]]; then
            python3 scripts/prepare_cube.py --destination "$cube"
        fi
        python3 scripts/check_artifact.py --prepared-cube "$cube"
        guest=${ONE_CLICK_CUBE_KERNEL_VMLINUX:-"$deploy/assets/kernel-artifacts/vmlinux"}
        if [[ ! -s "$guest" ]]; then
            [[ -z ${ONE_CLICK_CUBE_KERNEL_VMLINUX:-} ]] || die "Missing guest kernel: $guest"
            mkdir -p "$(dirname "$guest")"
            curl -fL --retry 3 https://github.com/TencentCloud/CubeSandbox/releases/download/kernel-release-260812-1/vmlinux-amd64 -o "$guest.part"
            mv "$guest.part" "$guest"
        fi
        export ONE_CLICK_DIST_VERSION=snapweave BUILDER_IMAGE=snapweave-cube-builder
        bash scripts/build_cube.sh --execute
        test -f "$bundle/install.sh"
        echo "Configure $bundle/.env before installation."
        ;;
    install)
        [[ -s "$bundle/.env" ]] || die "Missing $bundle/.env"
        [[ -c /dev/snapweave ]] || die 'Load the host module first (INSTALL.md).'
        cd "$bundle"
        sudo ./install.sh
        sudo ./smoke.sh
        ;;
    verify)
        make -C builder
        sudo "$python" scripts/run_tests.py --execute "$@"
        ;;
    record|measure)
        [[ -f config/env.local.sh ]] || die 'Configure config/env.local.sh first.'
        source config/env.local.sh
        [[ -n ${CUBE_API_KEY:-} && $CUBE_API_KEY != REPLACE_* ]] || die 'Configure the Cube credentials first.'
        "$python" scripts/doctor.py --require-module
        if [[ $stage == record ]]; then
            "$python" examples/freecad/run.py record "$1" "$work/assets/task_103" "$work/recording" "${@:2}"
        else
            make -C builder
            mkdir -p results
            log=$(mktemp "$PWD/results/freecad-XXXXXXXX.log")
            echo "Experiment log: $log"
            echo "Measurement results: ${log%.log}.json"
            sudo --preserve-env=CUBE_API_URL,CUBE_API_KEY,CUBE_PROXY_NODE_IP,CUBE_PROXY_PORT_HTTP,CUBE_SANDBOX_DOMAIN,CUBE_SSL_CERT_FILE,CUBE_XFS_STORAGE_ROOT \
                "$python" examples/freecad/run.py measure "$work/recording" --output "${log%.log}.json" \
                --catalog-parent "${CATALOG_PARENT:-/data/cubelet/log}" 2>&1 | tee "$log"
        fi
        ;;
esac
