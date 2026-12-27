#!/usr/bin/env bash
# Boot an isolated Linux guest. No host module, mount, Docker, or root required.
set -euo pipefail
cd "$(dirname "$0")/.."
export LC_ALL=C
usage() { echo "Usage: bash scripts/quick_run.sh [--nested | --tcg]"; }
nested=auto
accel=kvm
cpu=host
[[ $# -le 1 ]] || { usage >&2; exit 2; }
case ${1:-} in
    --help|-h) usage; exit 0 ;;
    --nested) nested=required ;;
    --tcg) accel=tcg ;;
    "") [[ -r /dev/kvm && -w /dev/kvm ]] || accel=tcg ;;
    *) usage >&2; exit 2 ;;
esac
if [[ $accel == tcg ]]; then
    nested=off
    cpu=max
elif [[ ! -r /dev/kvm || ! -w /dev/kvm ]]; then
    echo 'Nested guests require access to /dev/kvm.' >&2
    exit 1
fi
[[ $(uname -m) == x86_64 ]] || { echo "Requires x86-64 Linux" >&2; exit 1; }
for dep in qemu-system-x86_64 mkfs.xfs cpio gzip curl dpkg-deb bzip2 flock make gcc g++ bc flex bison /usr/bin/python3 /usr/bin/busybox; do
    command -v "$dep" >/dev/null || { echo "Missing $dep (see docs/quick-run.md)" >&2; exit 1; }
done
if readelf -l /usr/bin/busybox | grep 'INTERP' >/dev/null; then
    echo 'Install busybox-static for the guest initramfs.' >&2
    exit 1
fi
cache_root=${SNAPWEAVE_CACHE:-"${XDG_CACHE_HOME:-$HOME/.cache}/snapweave"}
cache=$(realpath -m "$cache_root/$(bash scripts/qemu/cache-key.sh)")
mkdir -p "$cache" results
logs=$(mktemp -d "$PWD/results/qemu-XXXXXXXX")
echo "Logs: $logs"
exec 9>"$cache/lock"
flock 9
if [[ ! -s "$cache/build/arch/x86/boot/bzImage" || ! -s "$cache/build/Module.symvers" || ! -f "$cache/ready" ]]; then
    echo "Building the guest kernel in $cache (first run only)"
    bash scripts/qemu/build.sh "$cache" 2>&1 | tee "$logs/build.log"
    touch "$cache/ready"
fi
flock -u 9

tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
root="$tmp/root"
mkdir -p "$tmp/module" "$root"/{bin,usr/bin,usr/lib,dev,sys,proc,tmp,run,etc,root,sw/{builder/build,scripts,code/{snapweave,lineage_catalog}}}
cp code/snapweave/{Makefile,snapweave.c,*.h} "$tmp/module/"
make -s -C "$cache/linux" O="$cache/build" M="$tmp/module" MO="$tmp/module" modules
cp "$tmp/module/snapweave.ko" "$root/"
gcc -static -O2 -Wall -Wextra -Werror -DSNAPWEAVE_TEST_KVM -Iscripts/qemu \
    code/snapweave/snapweave_test.c -o "$root/testdev"
make -s -C builder MANIFEST_BINARY="$root/sw/builder/build/build_manifest_cpp"
cp builder/build_manifest.py "$root/sw/builder/"
cp code/lineage_catalog/*.py "$root/sw/code/lineage_catalog/"
cp code/snapweave/test_run_readahead.py "$root/sw/code/snapweave/"
cp scripts/validate_{shared_layout,catalog_lifecycle}.py "$root/sw/scripts/"
install -m755 scripts/qemu/init "$root/init"
cp /usr/bin/busybox "$root/bin/"
ln -s busybox "$root/bin/sh"

# Copy only system Python, the standard library and the guest tools' ELF dependencies.
py=$(/usr/bin/python3 -I -S -c 'import sys; print("python%d.%d" % sys.version_info[:2])')
cp "/usr/bin/$py" /usr/bin/{cp,findmnt} /usr/sbin/filefrag "$root/usr/bin/"
ln -s "$py" "$root/usr/bin/python3"
tar -C /usr/lib --exclude=__pycache__ --exclude=dist-packages --exclude=site-packages \
    --exclude=sitecustomize.py -cf - "$py" | tar -C "$root/usr/lib" -xf -
ldd "$root/usr/bin/"* "$root/usr/lib/$py/lib-dynload/"*.so "$root/sw/builder/build/build_manifest_cpp" |
    awk '/=> \// {print $3} NF > 1 && $1 ~ /^\// {print $1}' | sort -u | xargs -r cp -L --parents -t "$root"
(cd "$root"; find . -print0 | cpio --quiet -o -0 -H newc | gzip -1 > "$tmp/initrd.gz")
truncate -s 1G "$tmp/disk.raw"
mkfs.xfs -q -m reflink=1 "$tmp/disk.raw"
echo "Booting QEMU ($accel, nested=$nested)"
timeout 180 qemu-system-x86_64 -accel "$accel" -cpu "$cpu" -m 2048 -smp 2 \
    -nodefaults -no-reboot -display none -serial stdio -nic none \
    -kernel "$cache/build/arch/x86/boot/bzImage" -initrd "$tmp/initrd.gz" \
    -append "console=ttyS0 quiet panic=1 sw_nested=$nested" \
    -drive "file=$tmp/disk.raw,format=raw,if=virtio,snapshot=on" 2>&1 |
    tr -d '\r' | tee "$logs/serial.log"
grep -Fxq SNAPWEAVE_QEMU_PASS "$logs/serial.log" || { echo 'Guest checks failed' >&2; exit 1; }
if [[ $nested == required ]]; then
    grep -q '^PASS: two nested KVM guests' "$logs/serial.log"
fi
