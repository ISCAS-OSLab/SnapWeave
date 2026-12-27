# Measure memory footprint and page sharing with the FreeCAD Opus trace

Run these commands from the SnapWeave repository root on a Cube storage host
with the SnapWeave kernel, module, VMM and Python SDK installed. The example
uses OSWorld task 103, the two-vCPU/4096 MiB desktop, and the recorded Opus
actions and timing. It needs no model endpoint. It leaves the resulting
template and checkpoints on your Cube deployment for reuse.

## Download and adapt the image

Install Docker, guestfish (Ubuntu package `libguestfs-tools`) and unzip. Use a Hugging Face account
with access to the OSWorld assets and image. Choose a work
directory with space for the 14.2 GB download, the extracted disk, a rootfs
tar and Docker layers. Use an empty or dedicated directory.

```bash
source .venv/bin/activate
source config/env.local.sh
python -m pip install huggingface_hub
hf auth login
export FREECAD_WORK="${FREECAD_WORK:-$PWD/_work/freecad}"
work="$FREECAD_WORK"
example="$PWD/examples/freecad"
bash "$example/prepare_image.sh" "$work/image" snapweave-freecad:local
hf download --repo-type dataset --revision v2026.06.24 xlangai/osworld_v2_assets_gated task_103/drawing.pdf task_103/ref.jpg --local-dir "$work/assets"
```

The image script verifies the release digest, repairs the ext4 filesystem in
the temporary copy extracted from the ZIP, and exports the root filesystem without the guest
swapfile. The Dockerfile adds Cube envd and Xvfb to the OSWorld desktop, and installs FreeCAD as required by task 103.

## Import the Opus trace

Obtain access to [the OSWorld trajectory dataset](https://huggingface.co/datasets/xlangai/osworld2.0-trajectory) with your own account. From the repository root, use the same work directory as above. If you already have the archive, skip the download.

```bash
work="${FREECAD_WORK:-$PWD/_work/freecad}"
hf download --repo-type dataset xlangai/osworld2.0-trajectory results_opus4.7_500steps.zip --local-dir "$work"
python3 examples/freecad/import_trace.py "$work/results_opus4.7_500steps.zip" "$work/assets/task_103"
```

You can also pass the extracted `claude-opus-4-7/tasks/103/traj.jsonl` as the first argument. The importer reads only the task 103 trajectory, preserves the 200 executable calls and their timing, and checks the SHA-256 digest in [task.json](task.json) before writing `opus-actions.jsonl` next to the drawing and reference image. The importer does not execute any actions.

Keep the archive, prepared trace, recordings and measurement logs private. They can contain task data and executable commands. For QEMU, prepare these inputs on the outer host and follow the [image import instructions](../../docs/full-run.md#import-freecad-and-compare-shared-frames). The guest needs no dataset credentials.

## Replay and take snapshots

Supply an image reference accessible to your Cube builder. For a local-image
deployment use the tag below. If your builder pulls from a registry, push the
image to your registry and pass that reference instead.

```bash
python "$example/run.py" template snapweave-freecad:local
# Set TEMPLATE_ID to the ID printed by the completed template build.
bash scripts/cube_run.sh record "$TEMPLATE_ID"
```

For a faster functional check, use `bash scripts/cube_run.sh record "$TEMPLATE_ID" --fast` **instead of** the record command above. In the QEMU full VM use `bash scripts/full_run.sh record --fast`. This skips waits for recorded start times through call 180. Each command still completes in order, including its own sleeps, GUI checks, screenshots and snapshots. The manifest stores `recording_timing` and actual offsets. With fast recording, inspect the screenshots carefully because the desktop has less time for background work. Use a separate recording directory for each run.

Both modes keep the recorded timing for the subsequent 20-call replay windows. The measurement log identifies the recording mode. Fast recordings are for functional checks and can give different frame counts from the original schedule.

The runner uploads the drawing and reference image, opens FreeCAD, and
replays calls 1–180 in one VM. It saves three checkpoints after calls 120, 140 and 180.
The paper used a snapshot every 20 calls and resumed recording from checkpoints
60, 100 and 140. The measured windows are the same, but the recording history can
affect which pages are resident. Use the results to compare modes on the same
recording. Exact frame counts can vary across recordings.
By default it preserves the recorded call spacing and the validated application,
window and menu targeting adaptations in [task.json](task.json).
The Terminal title match uses its home-directory suffix because Cube template
hostnames vary. Each window operation requires a unique matching target.

The recording directory holds screenshots, command results and snapshot IDs.
Inspect `call-0120.png` for the base plate with mounting holes,
`call-0140.png` for the SupportBracket and `call-0180.png` for the
Terminal containing the v5 modeling script. Inspect the restored continuations
and exported model before interpreting their sharing measurements.
The original trajectory uses both GUI operations and scripts entered through
the desktop Terminal and FreeCAD Python console.

## Device readahead

Cube reads memory snapshots from XFS and the desktop’s read-only root filesystem image from a separate image directory. Both contribute to the parent cgroup’s file cache. Bare-metal and QEMU runs keep the system defaults. If you want to compare settings with the reference host, check both paths on the machine running Cube. For the [QEMU experiment](../../docs/full-run.md#match-device-readahead), this is the Ubuntu VM.

```bash
findmnt -T /data/cubelet/storage/xfs -o SOURCE,TARGET,FSTYPE
findmnt -T /usr/local/services/cubetoolbox/cubebox_os_image -o SOURCE,TARGET,FSTYPE
lsblk -o NAME,MAJ:MIN,RA,ROTA,OPT-IO,MOUNTPOINTS
```

Both logical volumes on the reference host report an optimal I/O size of 131072 bytes (128 KiB). Linux 7.0.14 uses twice that size when initializing readahead, subject to a 128 KiB minimum and any larger existing value. This gives `read_ahead_kb=256`. To match the reference configuration on a dedicated test host, you can set that value on each backing device before restore. Restore the previous values afterward. The setting affects all workloads on a device.

Readahead populates the page cache. Linux’s separate 64 KiB fault-around window controls how many nearby cached pages a fault can map. Keep that window unchanged. SnapWeave clips both operations at source boundaries.

## Measure the three checkpoints

Run on a dedicated Cube host. **This command clears the host page cache and reclaimable slab caches before each mode** with `sync` and `drop_caches=3`. It uses sudo to read PFNs and briefly stops the three experiment VMMs during each scan. For the QEMU full run, these operations take place inside the Ubuntu VM.

```bash
bash scripts/cube_run.sh measure
```

The runner reads `$FREECAD_WORK/recording` (default `_work/freecad/recording`). Set `CATALOG_PARENT` to a directory on the snapshots' XFS filesystem if the default `/data/cubelet/log` is unavailable. After reboot, check `cubemastercli storage status` and wait for the snapshot node to report healthy before restoring VMs.

The experiment runs three modes in order. **Cube** restores each snapshot directly. **Own-source** uses the SnapWeave device with each snapshot mapped to its own file. **SnapWeave** routes inherited ranges to common source files. The two device modes use the same run-bounded native readahead policy.

In each mode, [the replay driver](run_scaled_three_generation_replay.py) restores three VMs concurrently and waits for all command services to be ready. The [desktop adapter](measurement_adapter.py) replays calls 121–140, 141–160 and 181–200 from a common start signal using the recorded spacing within each window. Each mode takes at least five minutes even with fast recording. After all three windows finish, [the PFN scanner](resident_sharing_funnel.py) stops the VMMs together, scans their guest RAM in packed region order, then resumes them for cleanup.

## Read the results

The log and matching JSON file are under `results/freecad-*`. Each invocation compares the three modes once.

### Memory footprint

After each cache drop, [the sampler](memory_accounting.py) checks the snapshot files with `mincore` and rejects a warm start. It reads `/sys/fs/cgroup/cube_sandbox/memory.current` before restore to establish a separate baseline for each mode. The parent cgroup covers the service and its sandbox cgroups. In QEMU, this counter belongs to the Ubuntu VM running Cube.

Sampling starts when all three VMs are ready. The runner waits up to two seconds between samples during replay and takes the last sample before freezing the VMMs. It subtracts the baseline and integrates the resulting footprint using the trapezoidal rule over the observed timestamps. Dividing by the sampled duration gives the time-weighted mean.

Each mode stores `host_memory_baseline`, `samples` and `host_memory_summary.parent_cgroup_current_delta`. Read `time_weighted_mean_mib` and `final_mib` for the mean and final footprint. For Own-source and SnapWeave, `savings_vs_cube_percent` reports `time_weighted_mean` and `final` as `100 * (Cube - mode) / Cube`. A negative value means higher memory use. A nonpositive Cube denominator yields `null`.

### Physical page sharing

For each mode the JSON contains `resident_sharing_funnel.counters_pages` and `counters_mib`. The four columns correspond to Table 4 of the [paper](https://arxiv.org/abs/2612.30388). A group of three checkpoints sharing one page contributes two saved copies.

| Column | Copies counted at the same guest page position |
| --- | --- |
| U | Potential savings from shared allocated extents in the canonical manifests |
| J | The subset of U jointly resident at the endpoint, including private copies |
| F | The subset of J still file-backed in multiple VMs |
| A | Actual copies avoided, determined by equal resident physical frame numbers across checkpoints |

The scan includes resident anonymous pages when checking PFN equality. It never faults absent pages into memory. A counts avoided copies of mapped pages. The parent cgroup also accounts for cached pages that are no longer mapped and other service memory. Adding A to the cgroup reduction would double count savings.

Sources: [OSWorld release](https://github.com/xlang-ai/OSWorld-V2/tree/v2026.06.24),
[image](https://huggingface.co/datasets/xlangai/v2-image),
[task assets](https://huggingface.co/datasets/xlangai/osworld_v2_assets_gated),
[Opus trajectories](https://www.modelscope.cn/datasets/xlangai/osworld2.0-trajectory).
