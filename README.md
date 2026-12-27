# SnapWeave

This repository contains the implementation of **[SnapWeave: Cross-Snapshot Page Sharing for Agent Sandboxes](https://arxiv.org/abs/2612.30388)** by Zhanbo Wang, Kai Lv, Jiangyun Zhu, Chengguang Xu, Feng Jin, and Mingyu Li.

AI agents can resume a sandbox from a checkpoint or branch into several VMs to explore different solutions. Related snapshots can share disk blocks through XFS reflinks, yet Linux may cache a separate copy of the same inherited page for each snapshot file. SnapWeave routes page faults to a common file and offset so that VMs share one cached copy. A write creates a private copy for the writer.

Across ten tasks, the paper reports a **9.9–30.6% reduction in mean execution memory footprint** compared with standard per-snapshot `mmap` restore when VMs run concurrently from three distinct checkpoints. This repository includes the Cube integration and the [FreeCAD experiment](examples/freecad/README.md) for measuring both the reduction in host memory footprint and the physical pages shared across snapshots.

[Paper PDF](https://arxiv.org/pdf/2612.30388) · [Quick run](docs/quick-run.md) · [Installation](INSTALL.md) · [Manifest builder](builder/README.md) · [Citation](#citation)

## How it works

- **Build a manifest offline.** The builder finds ranges backed by the same XFS extents and records a common source file and offset for each inherited range. The original snapshot files keep their format.
- **Restore through Cube.** Given a snapshot ID, the catalog looks up its manifest and passes it to Cube when requesting a new VM. A lease protects the source files until the VMM takes over.
- **Share pages on demand.** The VMM opens `/dev/snapweave` and creates one private mapping per guest-memory region. On a page fault, the kernel module resolves the address to its source page. VMs reading the same inherited page share a cached copy, and a guest write creates a private copy for that VM.

## Run SnapWeave

| Goal | Guide | Requirements |
|---|---|---|
| Check page sharing, copy-on-write, readahead and deletion | [Quick run](docs/quick-run.md) | x86-64 Ubuntu with QEMU. KVM is optional. |
| Measure FreeCAD memory sharing inside a VM | [Full QEMU run](docs/full-run.md) | Nested KVM, 32 vCPUs and 64 GiB RAM for the Ubuntu VM |
| Deploy Cube and run FreeCAD on a dedicated host | [Installation](INSTALL.md) and [FreeCAD experiment](examples/freecad/README.md) | Host kernel installation, reboot and reflink-enabled XFS |

After installing the [quick run dependencies](docs/quick-run.md), run this command from the repository root.

```bash
bash scripts/quick_run.sh
```

The first run builds and caches a small guest kernel. Look for `SNAPWEAVE_QEMU_PASS`. To require the nested KVM test, run `bash scripts/quick_run.sh --nested`. It checks that two guests read the same physical frame and that only the writer gets a private copy after a write.

### FreeCAD measurement

The full QEMU and bare-metal runs compare Cube, Own-source and SnapWeave on the same three checkpoints. **Each mode clears the page cache on the system running Cube.** In QEMU this happens inside the Ubuntu VM. The [results](examples/freecad/README.md#read-the-results) include the time-weighted mean and final memory footprint, their reductions relative to Cube, and the page sharing counters from Table 4. Each invocation runs one trial per mode. The paper reports the mean over five trials for the main footprint comparison.

The reference host uses 256 KiB of [device readahead](examples/freecad/README.md#device-readahead), and different device defaults can affect memory footprint and page sharing.

After deploying Cube and importing the FreeCAD assets and [Opus trace](examples/freecad/README.md#import-the-opus-trace) in the [full QEMU guide](docs/full-run.md), run the following on the outer host.

```bash
bash scripts/full_run.sh record --fast
bash scripts/full_run.sh measure
```

Omit `--fast` to preserve the original recording schedule. The flag skips waits during recording only. Both paths use the same replay schedule and measurement scripts.

Local builds, VM disks and credentials stay in `_work/` and `cache/`. Experiment logs and measurements go to `results/`. Keep these directories private when copying the source tree.

SnapWeave assumes immutable snapshots from a trusted group of VMs on one host.

## Build and check locally

Run from the repository root on Linux with Python 3.12+, Make, a C compiler, a C++17 compiler, Linux UAPI headers, and Rust with edition 2021 support. These checks use local files and need no root privileges.

```sh
make -C builder
python3 scripts/run_tests.py --source-only --execute
```

The runner checks file hashes, runs the unit tests, and compiles the CubeAPI metadata tests with `rustc`. Logs go to `results/tests-*/`. See the [builder guide](builder/README.md) for command-line options and the manifest format.

## Restore with SnapWeave

After [installing Cube](INSTALL.md), configure `config/env.local.sh`. Run the following commands on the Cube storage host with the IDs of the snapshots to register. Set `CATALOG` to a writable directory on the same reflink-enabled XFS filesystem as the memory files. The VMM must be able to read that directory at the same absolute path.

```sh
. .venv/bin/activate
. config/env.local.sh
export PYTHONPATH="$PWD/code${PYTHONPATH:+:$PYTHONPATH}"
catalog() { python -m lineage_catalog --root "$CATALOG" "$@"; }

# Register three related Cube snapshots.
catalog register "$S0_ID"
catalog register "$S1_ID"
catalog register "$S2_ID"

# Build all three manifests together, then restore S2.
catalog build "$S0_ID" "$S1_ID" "$S2_ID"
catalog restore "$S2_ID"
```

By default, `register` reads Cube’s local XFS snapshot metadata and resolves the recorded memory object. Set `CUBE_XFS_STORAGE_ROOT` if Cube stores its XFS data outside `/data/cubelet/storage/xfs`. Registration needs permission to create a hard link to the memory file. For a custom storage location, pass the file path after the snapshot ID. Pass every snapshot you want to include to `build`, which publishes one manifest per listed ID. `restore` passes the selected manifest to Cube and prints the new sandbox ID.

## Implementation

| Component | Source |
|---|---|
| Extent-based offline builder | `builder/build_manifest_cpp.cpp`, `builder/Makefile` |
| Snapshot source catalog | `code/lineage_catalog/` |
| Cube and VMM integration | `code/cube-overlay/`, `patches/snapweave-cube.patch` |
| Fault routing, mapping, reclaim and native readahead | `code/snapweave/`, `code/kernel-rmap/`, `code/host-native-ra/`, corresponding host patches |
| Mapping controls and correctness tests | `code/host-multivma-ra/`, `patches/`, `tests/`, `scripts/validate_*.py` |
| SDK, build inputs and version locks | `sdk/`, `config/*.example.sh`, `provenance/`, `tools/` |

The Cube integration is based on [CubeSandbox commit `a706c83`](https://github.com/TencentCloud/CubeSandbox/commit/a706c83e53b2dbe03b78985421d1612fbdb183e9). [The lock file](provenance/source-lock.json) records the upstream revision and file hashes. The manuals under `sdk/python/` describe the upstream Cube SDK, including examples in the full upstream checkout.

The preparation script applies the patch and verifies the resulting files against the overlay. Apply the patch only once.

## Citation

```bibtex
@misc{wang2026snapweave,
  title = {{SnapWeave}: Cross-Snapshot Page Sharing for Agent Sandboxes},
  author = {Wang, Zhanbo and Lv, Kai and Zhu, Jiangyun and Xu, Chengguang and Jin, Feng and Li, Mingyu},
  year = {2026},
  eprint = {2612.30388},
  archivePrefix = {arXiv},
  primaryClass = {cs.OS},
  url = {https://arxiv.org/abs/2612.30388}
}
```

## Licensing

Original SnapWeave user-space code, scripts, tests and documentation are licensed under [Apache-2.0](LICENSE) unless a file specifies different terms. The Linux kernel module and kernel patches are licensed under [GPL-2.0-only](LICENSES/GPL-2.0.txt). The [Linux syscall exception](LICENSES/Linux-syscall-note) applies where indicated by a file’s SPDX identifier.

Third-party files retain their respective licenses. See the [CubeSandbox license and notices](LICENSES/CubeSandbox.txt) and the [BSD-3-Clause license for the hypervisor](LICENSES/LICENSE-BSD-3-Clause). The Cube overlay contains modifications for SnapWeave.

The OSWorld trajectory, desktop image and task assets are obtained separately under their providers’ terms. See the [FreeCAD guide](examples/freecad/README.md) for access and local import instructions.
