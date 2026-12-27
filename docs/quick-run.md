# Quick run in QEMU

Run from the repository root on x86-64 Ubuntu 24.04. Install the prerequisites once:

```bash
sudo apt-get update
sudo apt-get install -y build-essential linux-libc-dev python3 ca-certificates curl dpkg-dev patch bzip2 flex bison bc libelf-dev libssl-dev cpio gzip busybox-static xfsprogs e2fsprogs util-linux qemu-system-x86
```

Run as a regular user. Allow at least 8 GiB of free disk for the build cache, plus space for temporary files. The guest uses two vCPUs and 2 GiB RAM.

```bash
bash scripts/quick_run.sh
```

The first run downloads and verifies the Ubuntu kernel source package, applies the SnapWeave patches and builds a minimal guest kernel. To use a local package, set `SNAPWEAVE_KERNEL_DEB` to its absolute path. The required version and SHA-256 are in [the kernel lock](../provenance/lineage-patch-lock.json). Set `SNAPWEAVE_JOBS` to adjust build parallelism (default 8). Set `SNAPWEAVE_CACHE` to move the kernel cache (default `$XDG_CACHE_HOME/snapweave` or `~/.cache/snapweave`).

Each run rebuilds the module, manifest builder and test program, then boots a guest with networking disabled and a temporary XFS disk. The guest checks shared physical frames, private writes, manifest layout, bounded readahead and snapshot deletion. It unloads the module before printing `SNAPWEAVE_QEMU_PASS`. A missing marker, a failed command or a guest timeout (180 seconds after launch) fails the run. See `results/qemu-*/serial.log` and, for a fresh kernel build, `build.log` in the same directory.

## Choose virtualization mode

By default the runner uses KVM when the user can access `/dev/kvm` and falls back to software emulation otherwise. With nested virtualization enabled, two small KVM guests inside QEMU read a shared page. After one writes, the test verifies that the other still reads the original data and the two frames differ. Look for `PASS: two nested KVM guests`. An explicit SKIP means only the outer guest checks ran.

```bash
# Require the two-guest test. Fail if nested KVM is unavailable.
bash scripts/quick_run.sh --nested

# Force software emulation and skip the two-guest test.
bash scripts/quick_run.sh --tcg
```

This run leaves the host kernel and storage configuration untouched. For the Cube VMM, snapshot restore and workload measurements, use the [dedicated host guide](../INSTALL.md).
