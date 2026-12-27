#!/usr/bin/env bash
# Persistent Ubuntu VM for the Cube + FreeCAD workflow.
set -euo pipefail
cd "$(dirname "$0")/.."
root=$PWD
vm=$root/_work/full
port=${SNAPWEAVE_SSH_PORT:-22872}
stage=${1:---help}
if (( $# )); then shift; fi
usage() {
    cat <<'HELP'
Usage: bash scripts/full_run.sh STAGE
  up                  Create or resume the isolated Ubuntu VM
  ssh [COMMAND...]    Open the VM shell or execute a command
  sync                Copy the public source tree
  setup               Sync source and prepare the VM disk and dependencies
  kernel              Install the locally built kernel in the VM
  bundle              Build Cube inside the VM
  deploy              Install the Cube bundle and smoke-test it
  verify              Check the VM deployment
  record [--fast]     Record three checkpoints. Set TEMPLATE_ID to reuse a template.
  measure             Measure memory and PFNs in three cold-cache runs inside Ubuntu
  image TAG ASSETS    Import a local Docker image and task_103 directory
  down                Request a clean shutdown, keeping both disks
HELP
}
die() { echo "$*" >&2; exit 1; }
remote() {
    ssh -F /dev/null -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=4 \
        -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile="$vm/known_hosts" \
        -p "$port" -i "$vm/key" ubuntu@127.0.0.1 "$@"
}
case "$stage" in
-h|--help) usage; exit ;;
up)
    [[ -r /dev/kvm && -w /dev/kvm ]] || die 'KVM access is required.'
    umask 077
    mkdir -p "$vm"
    chmod 700 "$vm"
    cd "$vm"
    exec 8>lock
    flock -n 8 || die 'VM setup already running.'
    if [[ -s pid ]] && kill -0 "$(cat pid)" 2>/dev/null; then die 'Already running. Use the ssh stage.'; fi
    if [[ ! -e os.qcow2 ]]; then
        base=noble-server-cloudimg-amd64.img
        url=https://cloud-images.ubuntu.com/noble/current
        for f in SHA256SUMS SHA256SUMS.gpg "$base"; do
            if [[ ! -s "$f" || "$f" == SHA256SUMS* ]]; then
                curl -fLsS --retry 3 "$url/$f" -o "$f.part"
                mv "$f.part" "$f"
            fi
        done
        gpgv --keyring /usr/share/keyrings/ubuntu-cloudimage-keyring.gpg SHA256SUMS.gpg SHA256SUMS
        awk -v name="$base" '$2 == "*" name || $2 == name {print $1 "  " name}' SHA256SUMS | sha256sum -c -
        [[ -f key ]] || ssh-keygen -q -t ed25519 -N '' -f key
        printf '#cloud-config\nssh_pwauth: false\nssh_authorized_keys:\n  - %s\n' "$(cat key.pub)" >user-data
        printf 'instance-id: snapweave-full\nlocal-hostname: snapweave-full\n' >meta-data
        cloud-localds seed.iso user-data meta-data
        qemu-img create -f qcow2 -F qcow2 -b "$vm/$base" os.qcow2 300G
    fi
    [[ -f data.raw ]] || truncate -s 300G data.raw
    qemu-system-x86_64 -name snapweave-full -accel kvm -cpu host -smp 32 -m 64G \
        -monitor unix:"$vm/monitor.sock",server=on,wait=off -display none -serial "file:$vm/serial.log" -daemonize -pidfile "$vm/pid" \
        -drive "file=$vm/os.qcow2,format=qcow2,if=none,id=os" -device virtio-blk-pci,drive=os,bootindex=1 \
        -drive "file=$vm/data.raw,format=raw,if=none,id=data" -device virtio-blk-pci,drive=data,serial=sw-cube-data \
        -drive "file=$vm/seed.iso,format=raw,if=virtio,readonly=on" \
        -nic "user,model=virtio-net-pci,hostfwd=tcp:127.0.0.1:$port-:22" 8>&-
    flock -u 8
    for i in {1..90}; do
        if remote true 2>/dev/null; then
            remote 'cloud-init status --wait && test -c /dev/kvm && hostname'
            exit
        fi
        sleep 2
    done
    die "SSH timeout. See $vm/serial.log" ;;
ssh) remote "$@" ;;
down) remote 'sudo shutdown -h now' ;;
setup)
    bash scripts/full_run.sh sync
    remote 'sudo bash SnapWeave/scripts/qemu/full-setup.sh && cd SnapWeave && bash scripts/setup_python.sh && make -C builder' ;;
kernel)
    linux=$root/_work/linux-lineage-patch
    out=$root/cache/lineage-patch/build
    mod=_work/snapweave-host/snapweave.ko
    [[ -s $mod && -s $out/arch/x86/boot/bzImage ]] || die 'Build with bash scripts/cube_run.sh kernel first.'
    version=$(make -s -C "$linux" O="$out" kernelrelease)
    [[ $version == 7.0.14-lineage-patch ]] || die "Unexpected kernel $version"
    pack=$(mktemp -d "$vm/modules.XXXXXXXX")
    trap 'rm -rf -- "$pack"' EXIT
    make -s -j8 -C "$linux" O="$out" INSTALL_MOD_PATH="$pack" INSTALL_MOD_STRIP=1 modules_install
    mkdir "$pack/boot"
    cp "$out/arch/x86/boot/bzImage" "$pack/boot/vmlinuz-$version"
    cp "$out/System.map" "$pack/boot/System.map-$version"
    cp "$out/.config" "$pack/boot/config-$version"
    tar -C "$pack" --exclude=build -cf - boot lib/modules |
        remote 'test "$(hostname)" = snapweave-full && sudo tar --no-same-owner -xf - -C /'
    tar cf - "$mod" | remote 'cd SnapWeave && tar xf -'
    remote "sudo depmod $version && sudo update-initramfs -c -k $version && sudo update-grub"
    echo "Reboot the VM with bash scripts/full_run.sh ssh sudo reboot, then use the deploy stage." ;;
bundle)
    remote 'cd SnapWeave && bash scripts/cube_run.sh bundle' ;;
deploy)
    bundle=_work/CubeSandbox/deploy/one-click/dist/cube-sandbox-one-click-snapweave
    remote 'test "$(hostname)" = snapweave-full && test -c /dev/kvm && cd SnapWeave && sudo bash scripts/load_snapweave_module.sh --execute'
    if ! remote "test -s SnapWeave/$bundle/install.sh"; then
        [[ -s $bundle/install.sh ]] || die 'Build with bash scripts/full_run.sh bundle first.'
        tar --exclude=.env -cf - "$bundle" | remote 'cd SnapWeave && tar xf -'
    fi
    remote 'cd SnapWeave && bash scripts/qemu/full-deploy.sh' ;;
verify|measure)
    [[ $# == 0 ]] || die "Unexpected arguments to $stage"
    mkdir -p results
    log=$(mktemp "$root/results/qemu-$stage-XXXXXXXX.log")
    echo "Log: $log"
    remote "cd SnapWeave && bash scripts/cube_run.sh $stage" 2>&1 | tee "$log"
    if [[ $stage == measure ]]; then
        file=$(sed -n 's@^Measurement results: .*/\(freecad-[a-zA-Z0-9]*\.json\)$@\1@p' "$log")
        [[ $file =~ ^freecad-[a-zA-Z0-9]+\.json$ ]] || die 'Missing measurement results path'
        remote "cat SnapWeave/results/$file" >"${log%.log}.json.part"
        mv "${log%.log}.json.part" "${log%.log}.json"
        echo "Local measurement results: ${log%.log}.json"
    fi ;;
record)
    [[ $# == 0 || ( $# == 1 && $1 == --fast ) ]] || die 'Expected record [--fast]'
    [[ ${TEMPLATE_ID:-} =~ ^[a-zA-Z0-9_-]*$ ]] || die 'Invalid TEMPLATE_ID'
    remote "cd SnapWeave && TEMPLATE_ID=${TEMPLATE_ID:-} bash scripts/qemu/full-record.sh ${1:-}" ;;
sync)
    remote 'mkdir -p ~/SnapWeave'
    tar --exclude='opus-actions.jsonl' --exclude='traj.jsonl' --exclude='results_opus4.7_500steps*' --exclude='__pycache__' --exclude='*.egg-info' --exclude='*.local.sh' --exclude='builder/build' \
        --exclude='*.ko' --exclude='*.o' -cf - builder code config docs examples patches provenance scripts sdk tests tools README.md INSTALL.md LICENSE LICENSES |
        remote 'tar xf - -C ~/SnapWeave' ;;
image)
    [[ $# == 2 ]] || die 'Expected image TAG ASSETS'
    python3 - "$2" <<'PY'
import hashlib, json, pathlib, sys
cfg = json.load(open("examples/freecad/task.json"))
trace = pathlib.Path(sys.argv[1]) / "opus-actions.jsonl"
if not trace.is_file() or hashlib.sha256(trace.read_bytes()).hexdigest() != cfg["actions_sha256"]:
    sys.exit(f"Run examples/freecad/import_trace.py to prepare {trace}")
for asset in cfg["uploads"]:
    path = pathlib.Path(sys.argv[1]) / asset["local_path"]
    if hashlib.sha256(path.read_bytes()).hexdigest() != asset["sha256"]:
        sys.exit(f"Invalid task asset: {path}")
PY
    id=$(docker image inspect --format '{{.Id}}' "$1")
    [[ $id =~ ^sha256:[0-9a-f]{64}$ ]] || die 'Invalid Docker image ID'
    dst=SnapWeave/_work/freecad/assets/task_103
    tar -C "$2" -cf - drawing.pdf ref.jpg opus-actions.jsonl | remote "mkdir -p $dst && tar xf - -C $dst"
    # Docker's classic and containerd stores may report different image IDs.
    fmt='{{json .RootFS.Layers}} {{json .Config.Entrypoint}} {{json .Config.Cmd}} {{json .Config.Env}}'
    digest=$(docker image inspect --format "$fmt" "$id" | sha256sum | cut -d' ' -f1)
    find_image() {
        remote "bash -s -- '$fmt' '$digest'" <<'GUEST'
set -eo pipefail
for candidate in $(sudo docker image ls --all --quiet --no-trunc | sort -u); do
    sum=$(sudo docker image inspect --format "$1" "$candidate" | sha256sum | cut -d' ' -f1)
    if [[ $sum == "$2" ]]; then echo "$candidate"; break; fi
done
GUEST
    }
    loaded=$(find_image)
    if [[ -z $loaded ]]; then
        docker save "$id" | remote 'sudo docker load'
        loaded=$(find_image)
    fi
    [[ $loaded =~ ^sha256:[0-9a-f]{64}$ ]] || die 'Guest layers or launch settings differ'
    remote "sudo docker tag $loaded snapweave-freecad:local && sudo docker image inspect --format '{{.Id}}' snapweave-freecad:local" ;;
*) usage >&2; exit 2 ;;
esac
