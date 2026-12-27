#!/usr/bin/env python3
"""Build opt-in reflink-folio manifests for a cohort of Cube snapshots.

Cube's ordinary snapshot restore maps each snapshot memory file directly.  XFS
reflink can make two files refer to the same physical extent, but ordinary
``mmap`` still gives each inode its own page cache.

This tool builds a *cohort-wide* canonical mapping from XFS physical blocks to
one of the supplied immutable memory files.  Each output manifest defaults to
its own snapshot file and overrides only ranges whose physical extent has a
different canonical source.  The existing /dev/snapweave module can map the
selected source page cache folio directly, so no change to ordinary Cube
restore is required.

This is intentionally a host-side, opt-in experiment.  It trusts ``filefrag
-v`` physical block reporting and must only be used with immutable snapshot
memory files on the same filesystem.  It does not infer parent-child lineage
or compare page bytes: equality is admitted solely by identical XFS physical
blocks.
"""

from __future__ import annotations

import argparse
import bisect
import json
import os
import re
import copy
import struct
import tempfile
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable


PAGE_SIZE = os.sysconf("SC_PAGE_SIZE")
FILEFRAG_LINE = re.compile(
    r"^\s*\d+:\s*(\d+)\.\.\s*(\d+):\s*(\d+)\.\.\s*(\d+):"
)
FILEFRAG_SIZE = re.compile(r"\((\d+) blocks of (\d+) bytes\)")


@dataclass(frozen=True)
class FileExtent:
    """One logical-to-physical extent, represented in filesystem blocks."""

    source: int
    logical_start: int
    logical_end: int
    physical_start: int

    @property
    def physical_end(self) -> int:
        return self.physical_start + (self.logical_end - self.logical_start)


@dataclass(frozen=True)
class CanonicalExtent:
    """A physical block interval and the selected file/logical source."""

    physical_start: int
    physical_end: int
    source: int
    source_logical_start: int


def root_run(command: list[str], *, timeout: float = 300) -> str:
    completed = subprocess.run(
        ["sudo", *command],
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
    )
    if completed.returncode:
        raise RuntimeError(
            f"command failed ({completed.returncode}): {' '.join(command)}\n"
            f"stdout={completed.stdout.strip()!r}\nstderr={completed.stderr.strip()!r}"
        )
    return completed.stdout


def snapshot_memory_file(snapshot_id: str) -> Path:
    """Resolve Cube's local XFS catalog entry to its immutable memory file."""
    if not snapshot_id or snapshot_id in {".", ".."} or Path(snapshot_id).name != snapshot_id:
        raise ValueError(f"invalid Cube snapshot ID: {snapshot_id!r}")
    root = Path(os.environ.get("CUBE_XFS_STORAGE_ROOT", "/data/cubelet/storage/xfs"))
    catalog = root / "snapshots" / snapshot_id / "metadata/catalog.json"
    entry = json.loads(catalog.read_bytes())
    if entry.get("snapshot_id") != snapshot_id or entry.get("backend", "xfs") != "xfs":
        raise ValueError(f"unexpected snapshot ID or backend in {catalog}")
    name = entry.get("memory_vol")
    if not isinstance(name, str) or name in {"", ".", ".."} or Path(name).name != name:
        raise ValueError(f"invalid memory_vol in {catalog}")

    volumes = root / "objects/volumes"
    kind = entry.get("memory_kind") or "volume"
    if kind == "volume":
        candidates = [volumes / name / name]
    elif kind == "snapshot":
        # XFS stores each snapshot under its origin volume, even for descendants.
        candidates = [origin / name for origin in volumes.iterdir() if origin.is_dir()]
    else:
        raise ValueError(f"unsupported memory_kind {kind!r} in {catalog}")
    matches = [path for path in candidates if path.is_file() and not path.is_symlink()]
    if len(matches) != 1:
        raise RuntimeError(f"expected one XFS file for {name!r} in {volumes}, found {len(matches)}")
    return matches[0]


def filefrag_extents(path: Path, source: int) -> tuple[int, list[FileExtent]]:
    """Return (filesystem block size, logical-to-physical allocated extents)."""
    # Fresh snapshots may still have delayed allocation. Resolve writeback
    # before trusting physical addresses; this syncs only the queried file.
    text = root_run(["filefrag", "-s", "-v", str(path)], timeout=300)
    block_size: int | None = None
    extents: list[FileExtent] = []
    for line in text.splitlines():
        size_match = FILEFRAG_SIZE.search(line)
        if size_match:
            block_size = int(size_match.group(2))
        match = FILEFRAG_LINE.match(line)
        if not match:
            continue
        if re.search(r"\b(unknown_loc|delalloc|unwritten|encoded|inline)\b", line):
            # Even a single-page delalloc extent can look numerically linear
            # (physical 0..0). Never admit it as evidence of shared storage.
            raise RuntimeError(f"unresolved or unsupported filefrag extent after sync for {path}: {line}")
        logical_start, logical_end, physical_start, physical_end = map(int, match.groups())
        if logical_end < logical_start or physical_end < physical_start:
            raise RuntimeError(f"invalid filefrag extent for {path}: {line}")
        if logical_end - logical_start != physical_end - physical_start:
            raise RuntimeError(
                f"non-linear filefrag extent is unsupported for {path}: {line}"
            )
        extents.append(
            FileExtent(
                source=source,
                logical_start=logical_start,
                logical_end=logical_end + 1,
                physical_start=physical_start,
            )
        )
    if block_size is None:
        raise RuntimeError(f"filefrag did not report a filesystem block size for {path}")
    return block_size, extents


def canonical_physical_extents(
    extents_by_source: Iterable[Iterable[FileExtent]],
) -> list[CanonicalExtent]:
    """Pick the lowest supplied source index for every physical interval.

    The deterministic source ordering is the order of the input files.  The
    algorithm is an interval sweep, not a per-page dictionary, so a cohort of
    large sparse RAM images remains practical.
    """
    flat = [extent for group in extents_by_source for extent in group]
    events: dict[int, list[tuple[bool, int]]] = {}
    for index, extent in enumerate(flat):
        events.setdefault(extent.physical_start, []).append((True, index))
        events.setdefault(extent.physical_end, []).append((False, index))

    active: set[int] = set()
    output: list[CanonicalExtent] = []
    positions = sorted(events)
    for index, position in enumerate(positions):
        for add, extent_index in events[position]:
            if add:
                active.add(extent_index)
            else:
                active.discard(extent_index)
        if index + 1 == len(positions):
            break
        next_position = positions[index + 1]
        if not active or position == next_position:
            continue
        chosen = min(
            (flat[item] for item in active),
            key=lambda item: (item.source, item.logical_start, item.physical_start),
        )
        item = CanonicalExtent(
            physical_start=position,
            physical_end=next_position,
            source=chosen.source,
            source_logical_start=chosen.logical_start + position - chosen.physical_start,
        )
        if (
            output
            and output[-1].physical_end == item.physical_start
            and output[-1].source == item.source
            and output[-1].source_logical_start
            + (output[-1].physical_end - output[-1].physical_start)
            == item.source_logical_start
        ):
            previous = output[-1]
            output[-1] = CanonicalExtent(
                physical_start=previous.physical_start,
                physical_end=item.physical_end,
                source=previous.source,
                source_logical_start=previous.source_logical_start,
            )
        else:
            output.append(item)
    return output


def canonical_slices(
    target: FileExtent,
    canonical: list[CanonicalExtent],
    canonical_starts: list[int],
) -> Iterable[tuple[int, int, int, int]]:
    """Yield logical target/source blocks for all canonical overlaps.

    Each item is ``(target_logical_start, blocks, source, source_logical_start)``.
    """
    position = target.physical_start
    index = max(0, bisect.bisect_right(canonical_starts, position) - 1)
    while position < target.physical_end:
        while index < len(canonical) and canonical[index].physical_end <= position:
            index += 1
        if index >= len(canonical) or canonical[index].physical_start > position:
            raise RuntimeError(
                f"canonical physical map has a gap at block {position} for source {target.source}"
            )
        item = canonical[index]
        end = min(target.physical_end, item.physical_end)
        yield (
            target.logical_start + position - target.physical_start,
            end - position,
            item.source,
            item.source_logical_start + position - item.physical_start,
        )
        position = end


def cube_saved_regions(size: int, low_memory_mib: int, mmio_gap_mib: int) -> list[dict[str, int]]:
    """Describe Cube's packed x86 RAM file layout used by these experiments."""
    low_bytes = min(size, low_memory_mib * 1024 * 1024)
    if size % PAGE_SIZE or low_bytes % PAGE_SIZE:
        raise RuntimeError("snapshot size and low-memory region must be page-aligned")
    if low_bytes == size:
        return [{"gpa": 0, "length": size, "file_offset": 0}]
    gap_bytes = mmio_gap_mib * 1024 * 1024
    if gap_bytes % PAGE_SIZE:
        raise RuntimeError("MMIO GPA gap must be page-aligned")
    return [
        {"gpa": 0, "length": low_bytes, "file_offset": 0},
        {
            "gpa": gap_bytes + low_bytes,
            "length": size - low_bytes,
            "file_offset": low_bytes,
        },
    ]


def file_range_to_gpa_runs(
    file_offset: int,
    length: int,
    regions: list[dict[str, int]],
) -> Iterable[tuple[int, int, int]]:
    """Translate a packed-file byte range to (GPA, length, source delta)."""
    end = file_offset + length
    covered = 0
    for region in regions:
        region_file_start = region["file_offset"]
        region_file_end = region_file_start + region["length"]
        start = max(file_offset, region_file_start)
        here_end = min(end, region_file_end)
        if start >= here_end:
            continue
        chunk = here_end - start
        yield region["gpa"] + start - region_file_start, chunk, start - file_offset
        covered += chunk
    if covered != length:
        raise RuntimeError(
            f"file range 0x{file_offset:x}+0x{length:x} is outside packed RAM regions"
        )


def merge_overlays(overlays: list[dict[str, int]]) -> list[dict[str, int]]:
    overlays.sort(key=lambda item: item["gpa"])
    output: list[dict[str, int]] = []
    for item in overlays:
        if item["length"] == 0:
            continue
        if output:
            previous = output[-1]
            if (
                previous["gpa"] + previous["length"] == item["gpa"]
                and previous["source"] == item["source"]
                and previous["source_offset"] + previous["length"] == item["source_offset"]
            ):
                previous["length"] += item["length"]
                continue
        output.append(dict(item))
    return output


def build_manifest(
    *,
    target_index: int,
    source_paths: list[Path],
    target_extents: list[FileExtent],
    canonical: list[CanonicalExtent],
    canonical_starts: list[int],
    regions: list[dict[str, int]],
    block_size: int,
) -> tuple[dict[str, Any], dict[str, int]]:
    """Make one sparse VMM manifest whose default remains the target file."""
    overlays: list[dict[str, int]] = []
    redirected_bytes = 0
    for extent in target_extents:
        for target_block, blocks, source, source_block in canonical_slices(
            extent, canonical, canonical_starts
        ):
            if source == target_index:
                continue
            file_offset = target_block * block_size
            length = blocks * block_size
            source_offset = source_block * block_size
            for gpa, piece_length, delta in file_range_to_gpa_runs(file_offset, length, regions):
                overlays.append(
                    {
                        "gpa": gpa,
                        "length": piece_length,
                        "source": source,
                        "source_offset": source_offset + delta,
                    }
                )
                redirected_bytes += piece_length
    overlays = merge_overlays(overlays)
    return (
        {
            "format": "reflink-folio/v1",
            "mapping_mode": "reflink-folio",
            "sources": [{"path": str(path)} for path in source_paths],
            "regions": [
                {
                    "gpa": region["gpa"],
                    "length": region["length"],
                    "default": {
                        "source": target_index,
                        "source_offset": region["file_offset"],
                    },
                }
                for region in regions
            ],
            "overlays": overlays,
        },
        {
            "redirected_bytes": redirected_bytes,
            "redirected_ranges": len(overlays),
        },
    )


def file_size(path: Path) -> int:
    return int(root_run(["stat", "-c", "%s", str(path)]).strip())


def selected_lookup_layout() -> str:
    selected = os.environ.get("LINEAGE_LOOKUP_LAYOUT", "auto").strip()
    if selected == "auto":
        parameter = Path("/sys/module/snapweave/parameters/lookup_btree")
        if parameter.exists():
            selected = "tree" if parameter.read_text().strip() in ("Y", "1") else "array"
        else:
            selected = "tree"
    if selected not in ("array", "tree"):
        raise ValueError("LINEAGE_LOOKUP_LAYOUT must be auto, array or tree")
    return selected


_INDEX_WORKSPACES: list[tempfile.TemporaryDirectory] = []


def index_workspace() -> Path:
    """Hold temporary builder payloads until durable manifests are written."""
    workspace = tempfile.TemporaryDirectory(prefix="lineage-index-")
    _INDEX_WORKSPACES.append(workspace)
    return Path(workspace.name)


def index_bytes(index: dict[str, Any], base: Path | None = None) -> bytes:
    count = index["count"]
    if index["layout"] not in ("array", "tree") or not isinstance(count, int) or not 0 <= count <= 262144:
        raise ValueError("invalid lookup index layout/count")
    version = index["format"].split("/")[-1]
    expected = (count if index["layout"] == "array" else ((count + 2) // 3) * 3) * (20 if version == "v2" else 32)
    if index["format"] in ("lineage-index/v1", "lineage-index/v2"):
        if len(index["data_hex"]) != expected * 2:
            raise ValueError("invalid inline index length")
        return bytes.fromhex(index["data_hex"])
    if index["format"] not in ("lineage-index-file/v1", "lineage-index-file/v2") or index["bytes"] != expected:
        raise ValueError("invalid binary index descriptor")
    path = Path(index["path"])
    if not path.is_absolute():
        if base is None:
            raise ValueError("relative binary index requires manifest directory")
        path = base / path
    with path.open("rb") as stream:
        data = stream.read(expected + 1)
    if len(data) != expected:
        raise ValueError("binary index length mismatch")
    return data


def complete_native_runs(manifest: dict[str, Any], region: dict[str, Any]) -> list[tuple[int, int, int, int]]:
    """Offline, region-relative (start, end, file offset, source) affine runs."""
    start, size = region['gpa'], region['length']
    base = region.get('default', manifest.get('default'))
    sparse = base is not None
    intervals = []
    for item in manifest.get('overlays' if sparse else 'extents', []):
        lo, hi = max(start, item['gpa']), min(start+size, item['gpa']+item['length'])
        if lo < hi:
            intervals.append((lo-start, hi-start, item['source_offset']+lo-item['gpa'], item['source']))
    intervals.sort()
    runs, cursor = [], 0
    def append(lo, hi, offset, source):
        if hi <= lo or any(v % PAGE_SIZE for v in (lo, hi, offset)):
            raise ValueError('invalid native run alignment or length')
        if not 0 <= source < len(manifest['sources']):
            raise ValueError('native run source outside catalog')
        if runs and runs[-1][1] == lo and runs[-1][3] == source and runs[-1][2]+lo-runs[-1][0] == offset:
            previous = runs[-1]
            runs[-1] = (previous[0], hi, previous[2], source)
        else:
            runs.append((lo, hi, offset, source))
    def gap(lo, hi):
        if base is None:
            raise ValueError('native runs have uncovered range without default')
        origin = base['source_offset'] + (0 if 'default' in region else start)
        append(lo, hi, origin+lo, base['source'])
    for lo, hi, offset, source in intervals:
        if lo < cursor:
            raise ValueError('overlapping native runs')
        if cursor < lo:
            gap(cursor, lo)
        append(lo, hi, offset, source)
        cursor = hi
    if cursor < size:
        gap(cursor, size)
    if not runs or runs[0][0] != 0 or runs[-1][1] != size:
        raise ValueError('native runs do not cover region')
    return runs


def write_manifest(path: Path, manifest: dict[str, Any]) -> dict[str, int]:
    """Persist a compact runtime JSON, shared raw indices and analysis JSON."""
    path = path.resolve()
    analysis = copy.deepcopy(manifest)
    if analysis.get('native_runs'):
        # New multi-VMA comparisons use bulk mapping. Historical runs can set
        # false explicitly; the VMM never silently downgrades a requested batch.
        analysis.setdefault('native_runs_batch', True)
    else:
        analysis['native_runs_batch'] = False
    if not analysis.get('native_runs'):
        attach_lookup_indices(analysis)
    binary_bytes = 0
    for number, region in enumerate(analysis["regions"]):
        if analysis.get('native_runs'):
            runs = complete_native_runs(analysis, region)
            if len(runs) > 262144:
                raise ValueError('native run count exceeds decoder limit')
            data = b''.join(struct.pack('<QQQII', lo, hi, offset, source, rank)
                            for rank, (lo, hi, offset, source) in enumerate(runs))
            target = path.with_name(f'{path.stem}.region-{number}.runs')
            with target.open('xb') as stream:
                stream.write(data)
            target.chmod(0o644)
            binary_bytes += len(data)
            region['native_run_index'] = dict(format='lineage-index-file/v1', layout='array',
                count=len(runs), bytes=len(data), path=target.name)
            # Neither lookup trees nor overlay JSON are consumed by this backend.
            region.pop('lookup_index', None)
            continue
        old = region["lookup_index"]
        data = index_bytes(old, path.parent)
        target = path.with_name(f"{path.stem}.region-{number}.idx")
        with target.open("xb") as stream:
            stream.write(data)
        target.chmod(0o644)
        binary_bytes += len(data)
        region["lookup_index"] = dict(format="lineage-index-file/" + old["format"].split("/")[-1], layout=old["layout"],
                                      count=old["count"], bytes=len(data), path=target.name)
    runtime = copy.deepcopy(analysis)
    # The old native-runs mmap experiment uses overlays instead of the device.
    runtime.pop("overlays", None)
    if runtime.get('native_runs'):
        runtime.pop('extents', None)
    analysis_path = path.with_suffix(".analysis.json")
    runtime["analysis_file"] = analysis_path.name
    analysis_raw = json.dumps(analysis, sort_keys=True, separators=(",", ":")).encode() + b"\n"
    runtime_raw = json.dumps(runtime, sort_keys=True, separators=(",", ":")).encode() + b"\n"
    for destination, data in ((analysis_path, analysis_raw), (path, runtime_raw)):
        with destination.open("xb") as stream:
            stream.write(data)
        destination.chmod(0o644)
    return dict(runtime_json_bytes=len(runtime_raw), binary_index_bytes=binary_bytes,
                analysis_json_bytes=len(analysis_raw),
                runtime_total_bytes=len(runtime_raw) + binary_bytes,
                all_artifact_bytes=len(runtime_raw) + binary_bytes + len(analysis_raw))


def load_analysis_manifest(path: Path) -> dict[str, Any]:
    path = path.resolve()
    runtime = json.loads(path.read_text())
    analysis = runtime.get("analysis_file")
    if analysis:
        runtime = json.loads((path.parent / analysis).read_text())
    for region in runtime.get("regions", []):
        for name in ('lookup_index', 'native_run_index'):
            index = region.get(name, {})
            if index.get("format") in ("lineage-index-file/v1", "lineage-index-file/v2"):
                index["path"] = str((path.parent / index["path"]).resolve())
    return runtime


def attach_lookup_indices(manifest: dict[str, Any]) -> dict[str, Any]:
    """Build region-relative indices offline, including default-only controls."""
    layout = selected_lookup_layout()
    for region in manifest.get("regions", []):
        if "lookup_index" in region:
            if region["lookup_index"]["layout"] != layout:
                raise RuntimeError("prebuilt index layout differs from selected mode")
            continue
        start, size = region["gpa"], region["length"]
        keys = []
        for o in manifest.get("overlays", []):
            lo, hi = max(start, o["gpa"]), min(start + size, o["gpa"] + o["length"])
            if lo < hi:
                keys.append((lo - start, hi - start, o["source"], o["source_offset"] + lo - o["gpa"]))
        keys.sort()
        if not keys:
            output = index_workspace() / "index.bin"
            output.touch(exist_ok=False)
            region["lookup_index"] = dict(format="lineage-index-file/v2", layout=layout,
                                          count=0, bytes=0, path=str(output))
            continue
        binary = Path(__file__).resolve().parent / "build/build_manifest_cpp"
        chosen = os.environ.get("LINEAGE_MANIFEST_BUILDER", "").strip()
        if chosen and chosen != "python":
            binary = Path(chosen).resolve()
        payload = "\n".join([str(len(keys))] + [" ".join(map(str, key)) for key in keys]) + "\n"
        output = index_workspace() / "index.bin"
        child = subprocess.run([str(binary), "--pack-index", layout, str(output)], input=payload,
                               text=True, capture_output=True, timeout=300, check=True)
        region["lookup_index"] = json.loads(child.stdout)
    return manifest


def manifest_builder_binary() -> Path | None:
    """Default to C++; Python reference requires an explicit selection."""
    selected = os.environ.get("LINEAGE_MANIFEST_BUILDER", "").strip()
    if selected == "python":
        return None
    binary = (Path(selected) if selected else
              Path(__file__).resolve().parent / "build/build_manifest_cpp")
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise RuntimeError(
            f"C++ manifest builder missing or not executable: {binary}. "
            f"Run make -C {Path(__file__).resolve().parent}; "
            "or explicitly set LINEAGE_MANIFEST_BUILDER=python for the reference backend."
        )
    return binary.resolve(strict=True)


def build_cohort(
    source_paths: list[Path],
    *,
    low_memory_mib: int,
    mmio_gap_mib: int,
) -> tuple[dict[Path, dict[str, Any]], dict[str, Any]]:
    """Build manifests and diagnostic metadata for a cohort of memory files."""
    if len(source_paths) < 2:
        raise ValueError("at least two snapshot memory files are required")
    source_paths = [path.resolve() for path in source_paths]
    if len(set(source_paths)) != len(source_paths):
        raise ValueError("source memory files must be distinct")

    binary = manifest_builder_binary()
    if binary is not None:
        index_dir = index_workspace()
        command = [str(binary), "--stdout", "--index-dir", str(index_dir), "--low-memory-mib", str(low_memory_mib),
                   "--mmio-gap-mib", str(mmio_gap_mib), "--lookup-layout", selected_lookup_layout()]
        for path in source_paths:
            command += ["--memory-file", str(path)]
        result = json.loads(root_run(command))
        if len(result["manifests"]) != len(source_paths):
            raise RuntimeError("native builder returned incorrect manifest count")
        return dict(zip(source_paths, [attach_lookup_indices(m) for m in result["manifests"]])), result["catalog"]

    sizes = [file_size(path) for path in source_paths]
    if len(set(sizes)) != 1:
        raise RuntimeError(f"snapshot memory sizes differ: {dict(zip(map(str, source_paths), sizes))}")
    size = sizes[0]
    if size % PAGE_SIZE:
        raise RuntimeError(f"snapshot size {size} is not page aligned")
    regions = cube_saved_regions(size, low_memory_mib, mmio_gap_mib)
    if sum(region["length"] for region in regions) != size:
        raise RuntimeError(f"packed RAM regions do not cover file size: {regions!r}")

    block_sizes: list[int] = []
    source_extents: list[list[FileExtent]] = []
    for index, path in enumerate(source_paths):
        block_size, extents = filefrag_extents(path, index)
        block_sizes.append(block_size)
        source_extents.append(extents)
    if len(set(block_sizes)) != 1 or block_sizes[0] != PAGE_SIZE:
        raise RuntimeError(
            f"only {PAGE_SIZE}-byte filefrag blocks are supported, got {block_sizes}"
        )

    canonical = canonical_physical_extents(source_extents)
    # Reuse one immutable lookup index across all extents and target manifests.
    canonical_starts = [item.physical_start for item in canonical]
    manifests: dict[Path, dict[str, Any]] = {}
    diagnostics: list[dict[str, Any]] = []
    for index, path in enumerate(source_paths):
        manifest, details = build_manifest(
            target_index=index,
            source_paths=source_paths,
            target_extents=source_extents[index],
            canonical=canonical,
            canonical_starts=canonical_starts,
            regions=regions,
            block_size=block_sizes[0],
        )
        manifests[path] = attach_lookup_indices(manifest)
        diagnostics.append(
            {
                "path": str(path),
                "source_index": index,
                "allocated_extent_count": len(source_extents[index]),
                **details,
            }
        )
    return manifests, {
        "format": "reflink-folio-catalog/v1",
        "page_size": PAGE_SIZE,
        "snapshot_file_size": size,
        "regions": regions,
        "sources": [str(path) for path in source_paths],
        "canonical_physical_ranges": len(canonical),
        "targets": diagnostics,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--snapshot",
        action="append",
        default=[],
        help="Cube snapshot ID; repeat for every member of the sharing cohort",
    )
    parser.add_argument(
        "--memory-file",
        action="append",
        default=[],
        help="absolute memory file path; repeat instead of --snapshot",
    )
    parser.add_argument("--output-dir", required=True, help="directory for manifests and catalog")
    parser.add_argument("--low-memory-mib", type=int, default=3072)
    parser.add_argument("--mmio-gap-mib", type=int, default=1024)
    args = parser.parse_args()
    if bool(args.snapshot) == bool(args.memory_file):
        parser.error("supply either repeated --snapshot or repeated --memory-file")
    root_run(["-v"], timeout=30)
    paths = (
        [snapshot_memory_file(snapshot_id) for snapshot_id in args.snapshot]
        if args.snapshot
        else [Path(item) for item in args.memory_file]
    )
    manifests, catalog = build_cohort(
        paths,
        low_memory_mib=args.low_memory_mib,
        mmio_gap_mib=args.mmio_gap_mib,
    )
    output_dir = Path(args.output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=False)
    for index, path in enumerate(paths):
        manifest_path = output_dir / f"source-{index}-reflink-folio.json"
        write_manifest(manifest_path, manifests[path.resolve()])
        catalog["targets"][index]["manifest"] = str(manifest_path)
    catalog_path = output_dir / "reflink-folio-catalog.json"
    catalog_path.write_text(json.dumps(catalog, indent=2) + "\n")
    print(f"catalog: {catalog_path}")
    for target in catalog["targets"]:
        print(
            f"source={target['source_index']} redirected={target['redirected_bytes']} bytes "
            f"ranges={target['redirected_ranges']} manifest={target['manifest']}"
        )


if __name__ == "__main__":
    main()
