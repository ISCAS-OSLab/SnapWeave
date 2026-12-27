# Run the FreeCAD comparison inside QEMU

This path runs a persistent Ubuntu 24.04 VM with nested KVM. Cube and SnapWeave run inside Ubuntu. Three nested desktop VMs replay continuations from different checkpoints. The Ubuntu VM measures Cube’s memory footprint during replay and scans physical frames after all three continuations finish. Use [a dedicated host](../INSTALL.md) for bare-metal performance measurements.

## Prepare the outer host

Run from the repository root on x86-64 Ubuntu 24.04. The VM uses 32 vCPUs, 64 GiB RAM, a 300 GiB sparse OS disk and a 300 GiB sparse XFS disk. Leave additional RAM and disk for kernel builds and image transfers. Ensure that nested virtualization is enabled and the current user can access /dev/kvm. The quick run with `--nested` checks this.

```bash
sudo apt-get install -y qemu-system-x86 qemu-utils cloud-image-utils ubuntu-keyring gpgv openssh-client curl ca-certificates build-essential python3 flex bison bc libelf-dev libssl-dev libdw-dev dwarves patch bzip2 zstd kmod
bash scripts/full_run.sh up
bash scripts/full_run.sh setup
```

The first boot downloads the Ubuntu cloud image, verifies its signed checksums and generates an SSH key. Only SSH is forwarded, on 127.0.0.1 port 22872. Set `SNAPWEAVE_SSH_PORT` before boot and use the same value for subsequent commands to change the port. Keep `_work/full` private and in place. The guest has outbound network access. The setup step formats only the VM's blank disk with serial `sw-cube-data` and mounts it at /data/cubelet. It also installs Docker and the Python SDK in the VM.

## Boot the SnapWeave kernel and deploy Cube

Build the kernel on the outer host. The second command stages modules locally and installs the kernel **inside the VM only**. Reboot the VM and wait for SSH to return.

```bash
bash scripts/cube_run.sh kernel
bash scripts/full_run.sh kernel
bash scripts/full_run.sh ssh sudo reboot
```

Check for `7.0.14-lineage-patch` and a working KVM device. Build Cube inside Ubuntu, then install it and run the checks. If you already have a built bundle in the default location from [INSTALL.md](../INSTALL.md), skip the bundle step. Deploy uses the VM bundle first, otherwise it transfers the local bundle without its .env file.

```bash
bash scripts/full_run.sh ssh 'uname -r && test -c /dev/kvm'
bash scripts/full_run.sh bundle
bash scripts/full_run.sh deploy
bash scripts/full_run.sh verify
```

## Match device readahead

On the [FreeCAD reference host](../examples/freecad/README.md#device-readahead), Linux doubles the disks’ 128 KiB optimal I/O size to set readahead to **256 KiB**. QEMU runs use the guest’s defaults unless you override them.

**Optional.** After recording, run this block on the outer host instead of the `measure` command below to match the reference setting on both the image disk (`vda`) and the snapshot disk (`vdb`). It restores the previous values on exit.

```bash
(
  set -eu
  guest() { bash scripts/full_run.sh ssh "$@"; }
  guest 'test "$(findmnt -n -o SOURCE -T /usr/local/services/cubetoolbox/cubebox_os_image)" = /dev/vda1'
  guest 'test "$(findmnt -n -o SOURCE -T /data/cubelet/storage/xfs)" = /dev/vdb && test "$(cat /sys/block/vdb/serial)" = sw-cube-data'
  image=/sys/block/vda/queue/read_ahead_kb
  snapshots=/sys/block/vdb/queue/read_ahead_kb
  old_image=$(guest "cat $image")
  old_snapshots=$(guest "cat $snapshots")
  restore_readahead() {
    guest "echo $old_image | sudo tee $image; echo $old_snapshots | sudo tee $snapshots"
  }
  trap restore_readahead EXIT
  guest "echo 256 | sudo tee $image $snapshots"
  test "$(guest "cat $image")" = 256
  test "$(guest "cat $snapshots")" = 256
  bash scripts/full_run.sh measure
)
```

## Import FreeCAD and compare shared frames

Use an existing Docker image on the outer host and a directory containing `drawing.pdf`, `ref.jpg` and `opus-actions.jsonl`. See [image preparation](../examples/freecad/README.md) and [local trajectory import](../examples/freecad/README.md#import-the-opus-trace). The import checks all three file digests and matches Docker layers, command, entry point and environment across the two hosts. The VM uses CubeMaster's local Docker exporter. Installing both skopeo and umoci switches CubeMaster to a registry-based exporter, so keep them off this VM when using a local tag. Use an image built from the documented OSWorld release with the Cube desktop entry point.

```bash
bash scripts/full_run.sh image snapweave-freecad:local /path/to/assets/task_103
bash scripts/full_run.sh record --fast
bash scripts/full_run.sh measure
```

To skip a repeat template build, run `TEMPLATE_ID=tpl-... bash scripts/full_run.sh record --fast` with a ready FreeCAD template from this VM. The script refuses to overwrite an existing recording. Move it to a separate directory inside the VM before recording again.

Omit `--fast` for the original recording schedule. Fast mode removes only the wait for each recorded start time. Check the screenshots in `~/SnapWeave/_work/freecad/recording` in the VM before interpreting the results. Both modes preserve checkpoints 120, 140 and 180 and the recorded timing of the 20 calls replayed from each. Each mode starts with a cold cache inside the VM. Compare Cube, Own-source and SnapWeave using [the footprint and page sharing results](../examples/freecad/README.md#read-the-results). The outer host stores the log and JSON in `results/qemu-measure-*`. The VM retains the original files in `~/SnapWeave/results/freecad-*`.

## Manage the VM

```bash
bash scripts/full_run.sh ssh
# After exiting the SSH session, request shutdown from the outer host.
bash scripts/full_run.sh down
```

Use `up` to resume. Reload the module after reboot with `bash scripts/full_run.sh ssh 'cd SnapWeave && sudo bash scripts/load_snapweave_module.sh --execute'`. Use `sync` after editing the source. It leaves the VM's local credentials, recording and build directories in place.
