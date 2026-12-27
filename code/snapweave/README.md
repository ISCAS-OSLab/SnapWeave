# Host memory module

The VMM uses this module to back a guest memory region with one private mapping. Faults on inherited runs resolve to the selected snapshot file and offset; a guest write creates a private page. The VMM imports an offline lookup index. Index entries occupy 20 bytes in the module; start page, page count and source page use 4 KiB units. Reverse mapping uses native kernel file-page indices and VMA offsets. The matching host patches support source-file reclaim and native run-bounded readahead.

Build from the artifact root with `bash scripts/build_module.sh`. Set `KDIR` to the matching configured kernel build directory if it differs from the running kernel's build tree. Load this standalone build with `sudo bash scripts/load_snapweave_module.sh --module code/snapweave/snapweave.ko --execute`. The userspace window test can run separately with `make -C code/snapweave test-window`.

Source-file reverse mapping is enabled by default and requires the matching patched host kernel.

The native readahead switch (`enable_native_run_readahead`) and the replacement policy (`enable_run_readahead`) are distinct and mutually exclusive. The native default depends on the kernel API available at build time. Use the experiment runner to select the intended policy.

See the [index format](../../builder/README.md) and [host installation and validation](../../INSTALL.md).
