# Standalone C++ manifest builder

Build on Linux with a C++17 compiler and Linux UAPI headers (no JSON library,
Python, or filefrag dependency for the executable):

```bash
cd builder
make
./build/build_manifest_cpp --help
```

The standalone tool accepts **memory file paths**, not snapshot IDs. Supply
immutable snapshots in canonical priority order, lowest index first:

```bash
sudo ./build/build_manifest_cpp \
  --memory-file /absolute/path/to/A-memory \
  --memory-file /absolute/path/to/B-memory \
  --low-memory-mib 3072 --mmio-gap-mib 1024 \
  --output-dir /absolute/path/to/new-manifests
```

The output directory must not exist; its parent must exist. Files have the same
`reflink-folio/v1` schema and naming as the Python builder. Each runtime JSON
references raw binary `.idx` files; overlays are in a separate `.analysis.json`.
`--stdout --index-dir EMPTY_DIR` instead emits one JSON object containing
analysis-rich `manifests` (input order) and `catalog`, while writing raw indices
to a caller-owned, existing empty directory. Diagnostics and phase timings go to stderr. CLI timings exclude
opening inputs and writing output files; they are not total process latency.

The implementation reads FIEMAP metadata with `FIEMAP_FLAG_SYNC`, not snapshot
page contents. It requires 4-KiB XFS blocks, same-device/equal-sized distinct
regular files, aligned extents, and a valid packed GPA layout. Unresolved,
unwritten, encoded, and unsupported extent flags are rejected. Size/mtime/ctime
are rechecked before output. These checks do not make a mutable file immutable:
callers must keep snapshots unchanged for construction and subsequent use.

Canonical selection uses the same source/logical/physical ordering as Python,
with an ordered active set and binary search over canonical intervals. Sparse
holes retain the target's default mapping; only shared physical intervals with
a different canonical owner become overlays.

## Runtime index and validation

Use `--lookup-layout tree` to select the offline tree explicitly. The VMM reads the runtime JSON and its binary index payloads; it does not require the separate overlay analysis JSON. Keep the index files with the runtime manifest. The Python wrapper selects the C++ builder by default; `LINEAGE_MANIFEST_BUILDER=python` selects the reference implementation.

The lookup index stores the region-relative start page, page
count, source page, source ID and rank as five little-endian 32-bit fields.
Page fields use 4 KiB units.
The separate bulk-mmap comparison retains its native-run ABI.
