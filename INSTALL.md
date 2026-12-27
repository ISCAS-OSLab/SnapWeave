# Install SnapWeave on a Cube host

For a functional check without a host installation, use the [QEMU quick run](docs/quick-run.md). For the full deployment, start in the repository root on a dedicated x86-64 Ubuntu host with KVM, cgroup v2, Docker and Python 3.12+. Keep related snapshots on the same reflink-enabled XFS mount at `/data/cubelet`. Reserve at least 30 GiB for the kernel build, plus space for sources and Cube images.

## Check prerequisites

```bash
bash scripts/install_host_deps.sh --execute
sudo apt-get install -y bc bison flex patch dwarves libdw-dev libncurses-dev cpio rsync bzip2 nodejs npm
bash scripts/setup_python.sh
source .venv/bin/activate
python scripts/doctor.py
xfs_info /data/cubelet
docker info >/dev/null
```

Check that the doctor passes and XFS reports `reflink=1`. Run the remaining commands from the same repository root. The examples assume a fresh host with no existing Cube installation.

## Build and boot the host kernel

Build the **7.0.14-lineage-patch** host kernel from Ubuntu’s pinned source package:

```bash
bash scripts/cube_run.sh kernel
```

The script verifies the Ubuntu source package against the [pinned SHA-256](provenance/lineage-patch-lock.json). To use a local copy, set `SNAPWEAVE_KERNEL_DEB` to its absolute path before the build. The QEMU cache is separate and cannot supply a Cube host kernel.

Install the kernel and its modules alongside the current kernel:

```bash
src="$PWD/_work/linux-lineage-patch"
out="$PWD/cache/lineage-patch/build"
make -s -C "$src" O="$out" kernelrelease
sudo make -C "$src" O="$out" modules_install
sudo make -C "$src" O="$out" install
```

Verify the initramfs and boot entry. Sign the kernel and module if Secure Boot requires it. Boot the new kernel, return to the repository root, and load the module before starting VMs:

```bash
source .venv/bin/activate
sudo bash scripts/load_snapweave_module.sh --execute
python scripts/doctor.py --require-module
sudo env TMPDIR=/var/tmp "$PWD/.venv/bin/python" scripts/validate_shared_layout.py --execute
```

The build places the module at `_work/snapweave-host/snapweave.ko`. The loader checks the running kernel before inserting it. Verify that `/dev/snapweave` is a character device and that `/sys/module/snapweave/parameters/enable_file_rmap` reads `Y`. Build the VMM from the same checkout so that it opens this device.

The device check should report `"status": "PASS"`.

## Build and install Cube

Build the patched Cube bundle. This stage checks out the pinned Cube commit, applies the VMM and control-plane changes, checks the overlay, downloads the guest kernel, and runs the Docker builder. The bundle and its unpacked directory are under `_work/CubeSandbox/deploy/one-click/dist/`.

```bash
bash scripts/cube_run.sh bundle
bundle="$PWD/_work/CubeSandbox/deploy/one-click/dist/cube-sandbox-one-click-snapweave"
cp -n "$bundle/env.example" "$bundle/.env"
${EDITOR:-vi} "$bundle/.env"
```

Review the node IP, storage paths, network and credentials in `.env`. For local FreeCAD images, add `CUBEMASTER_NATIVE_ROOTFS_EXPORT_ENABLED=0` to the bundle's `.env` before installation. CubeMaster uses the local Docker daemon when skopeo and umoci are not both installed. Ensure the catalog parent exists on XFS, for example with `sudo mkdir -p /data/cubelet/log`. The next command runs the upstream installer and smoke test with sudo. It changes services on this host.

```bash
bash scripts/cube_run.sh install --execute
cp -n config/env.example.sh config/env.local.sh
${EDITOR:-vi} config/env.local.sh
```

Set the SDK endpoint, API key, proxy node and domain in `config/env.local.sh` to the values for this installation. Keep both configuration files private.

## Verify the deployment

Run on an idle host before restoring VMs:

```bash
bash scripts/cube_run.sh verify
```

Check each PASS, FAIL or SKIP and the logs in `results/tests-*/`. If there is no free swap, the CoW swap check can skip. To temporarily enable and then remove a 64 MiB swap file, run `bash scripts/cube_run.sh verify --temporary-swap`. The low-level runner supports custom XFS storage with `scripts/run_tests.py --storage /path/to/xfs`.

## Run the FreeCAD comparison

Follow the [FreeCAD guide](examples/freecad/README.md) to obtain the gated image and task assets, create a template and run the record and measure stages. All three modes use the same recorded actions. Measurement clears the machine’s caches before each mode and briefly stops the experiment VMMs for the endpoint PFN scan. The QEMU test does not collect Cube performance numbers.
