"""Scan a frozen Cube frontier, grouping PFNs by guest page and checkpoint."""
import array
import bisect
from collections import defaultdict
from contextlib import contextmanager
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
from typing import Any

import build_manifest as reflink

PAGE_SIZE = os.sysconf("SC_PAGE_SIZE")
PRESENT = 1 << 63
FILE_PAGE = 1 << 61
PFN_MASK = (1 << 55) - 1
FIELDS = {
    "U": "allocated_opportunity_copy_savings",
    "J": "joint_resident_copy_savings",
    "F": "joint_file_backed_copy_savings",
    "A": "actual_cross_generation_pfn_copy_savings",
}
MAP_HEADER = re.compile(
    r"^(?P<start>[0-9a-f]+)-(?P<end>[0-9a-f]+)\s+(?P<perms>\S+)\s+"
    r"(?P<offset>[0-9a-f]+)\s+(?P<dev>\S+)\s+(?P<inode>\d+)\s*(?P<path>.*)$"
)


def vmm_pid_pattern(sandbox_id: str) -> str:
    # An unanchored pattern also matches the sudo process carrying the pgrep
    # pattern in its arguments. Match the shim executable and a complete ID.
    return (
        r"^([^[:space:]]*/)?containerd-shim-cube-rs([[:space:]].*)?"
        rf"[[:space:]]-id[[:space:]]+{re.escape(sandbox_id)}([[:space:]]|$)"
    )


def vmm_pid(sandbox_id: str, timeout: float = 45) -> int:
    deadline = time.monotonic() + timeout
    pattern = vmm_pid_pattern(sandbox_id)
    while time.monotonic() < deadline:
        result = subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True)
        for line in result.stdout.splitlines():
            if line.strip().isdigit():
                return int(line.strip())
        time.sleep(0.25)
    raise TimeoutError(f"could not find VMM PID for {sandbox_id}")


def proc_maps(pid: int) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in Path(f"/proc/{pid}/maps").read_text().splitlines():
        match = MAP_HEADER.match(line)
        if not match:
            continue
        rows.append(
            {
                "start": int(match.group("start"), 16),
                "end": int(match.group("end"), 16),
                "perms": match.group("perms"),
                "file_offset": int(match.group("offset"), 16),
                "device": match.group("dev"),
                "inode": int(match.group("inode")),
                "path": match.group("path").strip().removesuffix(" (deleted)"),
            }
        )
    return rows


def file_page_mapping(
    page: int,
    regions: list[dict[str, int]],
) -> tuple[int, int] | None:
    """Map one packed snapshot-file page to (guest GPA page, file page)."""
    file_page = 0
    for region in regions:
        region_pages = region["length"] // PAGE_SIZE
        if file_page <= page < file_page + region_pages:
            return region["gpa"] // PAGE_SIZE + page - file_page, page
        file_page += region_pages
    return None


def memory_segments(
    sandbox_id: str,
    regions: list[dict[str, int]],
    lineage: bool,
) -> dict[str, Any]:
    """Return the host VMA corresponding to each Guest RAM region.

    A multi-region GuestMemory is represented by one host mmap per region.
    The largest VMA alone is therefore insufficient for PFN measurements.
    """
    pid = vmm_pid(sandbox_id)
    rows = proc_maps(pid)
    if lineage:
        candidates = [row for row in rows if row["path"] == "/dev/snapweave"]
    else:
        candidates = [
            row
            for row in rows
            if "memory-ranges" in row["path"] or row["path"].endswith("-memory")
        ]

    unused = list(candidates)
    segments: list[dict[str, Any]] = []
    for region in regions:
        expected_size = region["length"]
        matches = [
            row
            for row in unused
            if row["end"] - row["start"] == expected_size
        ]
        if len(matches) != 1:
            raise RuntimeError(
                f"expected exactly one memory VMA of {expected_size} bytes for "
                f"{sandbox_id} region {region}; found {len(matches)} from {candidates}"
            )
        row = matches[0]
        unused.remove(row)
        segments.append({"pid": pid, "region": region, **row})
    return {"pid": pid, "segments": segments}


@contextmanager
def stopped_frontier(descriptors):
    stopped = []
    try:
        for pid in sorted({item["pid"] for item in descriptors}):
            os.kill(pid, signal.SIGSTOP)
            stopped.append(pid)
        time.sleep(0.2)
        for pid in stopped:
            if not re.search(r"^State:\s+T", Path(f"/proc/{pid}/status").read_text(), re.M):
                raise RuntimeError(f"VMM {pid} did not stop")
        yield
    finally:
        for pid in stopped:
            try:
                os.kill(pid, signal.SIGCONT)
            except ProcessLookupError:
                pass


def compile_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    overlays = manifest["overlays"]
    return {
        "manifest": manifest,
        "overlay_starts": [int(item["gpa"]) for item in overlays],
    }


def packed_page_gpa(page: int, regions: list[dict[str, int]]) -> int:
    mapping = file_page_mapping(page, regions)
    if mapping is None:
        raise RuntimeError(f"packed page {page} is outside Guest RAM")
    return int(mapping[0]) * PAGE_SIZE


def resolved_source(
    compiled: dict[str, Any], page: int, regions: list[dict[str, int]]
) -> tuple[str, int]:
    manifest = compiled["manifest"]
    gpa = packed_page_gpa(page, regions)
    overlays = manifest["overlays"]
    index = bisect.bisect_right(compiled["overlay_starts"], gpa) - 1
    if index >= 0:
        overlay = overlays[index]
        if gpa < int(overlay["gpa"]) + int(overlay["length"]):
            source = manifest["sources"][int(overlay["source"])]
            return str(source["path"]), int(overlay["source_offset"]) + gpa - int(
                overlay["gpa"]
            )
    for region in manifest["regions"]:
        start = int(region["gpa"])
        if start <= gpa < start + int(region["length"]):
            default = region["default"]
            source = manifest["sources"][int(default["source"])]
            return str(source["path"]), int(default["source_offset"]) + gpa - start
    raise RuntimeError(f"GPA 0x{gpa:x} has no manifest mapping")


def read_pagemap(pid: int, segments: list[dict[str, Any]]) -> array.array[int]:
    entries = array.array("Q")
    fd = os.open(f"/proc/{pid}/pagemap", os.O_RDONLY)
    try:
        for segment in segments:
            start = int(segment["start"])
            pages = int(segment["length"]) // PAGE_SIZE
            expected = pages * 8
            raw = os.pread(fd, expected, (start // PAGE_SIZE) * 8)
            if len(raw) != expected:
                raise RuntimeError(
                    f"short pagemap read for VMM {pid}: {len(raw)} != {expected}"
                )
            part = array.array("Q")
            part.frombytes(raw)
            if sys.byteorder != "little":
                part.byteswap()
            entries.extend(part)
    finally:
        os.close(fd)
    return entries


def add_page_counter(counters: dict[str, int], key: str, value: int = 1) -> None:
    counters[key] = counters.get(key, 0) + value


def worker(payload):
    regions = payload["regions"]
    manifests = [
        compile_manifest(reflink.load_analysis_manifest(Path(path)))
        for path in payload["canonical_manifests"]
    ]
    instances = payload["instances"]
    page_count = sum(int(region["length"]) for region in regions) // PAGE_SIZE
    entries = [
        read_pagemap(int(instance["pid"]), instance["segments"])
        for instance in instances
    ]
    if any(len(item) != page_count for item in entries):
        raise RuntimeError("Guest-RAM pagemap length does not match packed snapshot")

    group_names: list[str] = []
    group_instances: dict[str, list[int]] = defaultdict(list)
    group_manifest: dict[str, int] = {}
    for index, instance in enumerate(instances):
        group = str(instance["group"])
        if group not in group_instances:
            group_names.append(group)
        group_instances[group].append(index)
        group_manifest[group] = int(instance["source_index"])

    counters: dict[str, int] = {}
    instance_residency: list[dict[str, int]] = [
        {"anonymous": 0, "file": 0, "absent": 0} for _ in instances
    ]
    for page in range(page_count):
        tokens = {
            group: resolved_source(
                manifests[group_manifest[group]], page, regions
            )
            for group in group_names
        }
        token_groups: dict[tuple[str, int], set[str]] = defaultdict(set)
        for group, token in tokens.items():
            token_groups[token].add(group)
        opportunity = sum(max(0, len(groups) - 1) for groups in token_groups.values())
        if opportunity:
            add_page_counter(counters, "allocated_opportunity_positions")
            add_page_counter(counters, "allocated_opportunity_copy_savings", opportunity)

        records_by_group: dict[str, list[tuple[int, int]]] = defaultdict(list)
        all_records: list[tuple[int, str, int, bool]] = []
        for instance_index, instance_entries in enumerate(entries):
            entry = int(instance_entries[page])
            if not entry & PRESENT:
                instance_residency[instance_index]["absent"] += 1
                continue
            pfn = entry & PFN_MASK
            if not pfn:
                raise RuntimeError(
                    "present pagemap entry has no visible PFN; run the funnel worker "
                    "with CAP_SYS_ADMIN/root privileges"
                )
            is_file = bool(entry & FILE_PAGE)
            instance_residency[instance_index][
                "file" if is_file else "anonymous"
            ] += 1
            group = str(instances[instance_index]["group"])
            records_by_group[group].append((pfn, int(is_file)))
            all_records.append((instance_index, group, pfn, is_file))
            add_page_counter(counters, "resident_mappings")
            add_page_counter(
                counters,
                "resident_file_mappings" if is_file else "resident_anonymous_mappings",
            )

        resident_token_groups: dict[tuple[str, int], set[str]] = defaultdict(set)
        resident_file_token_groups: dict[tuple[str, int], set[str]] = defaultdict(set)
        for group, records in records_by_group.items():
            resident_token_groups[tokens[group]].add(group)
            if any(record[1] for record in records):
                resident_file_token_groups[tokens[group]].add(group)
        resident_opportunity = sum(
            max(0, len(groups) - 1) for groups in resident_token_groups.values()
        )
        file_opportunity = sum(
            max(0, len(groups) - 1)
            for groups in resident_file_token_groups.values()
        )
        if resident_opportunity:
            add_page_counter(counters, "joint_resident_positions")
            add_page_counter(
                counters, "joint_resident_copy_savings", resident_opportunity
            )
        if file_opportunity:
            add_page_counter(counters, "joint_file_backed_positions")
            add_page_counter(
                counters, "joint_file_backed_copy_savings", file_opportunity
            )

        pfn_groups: dict[int, set[str]] = defaultdict(set)
        for _, group, pfn, _ in all_records:
            if pfn:
                pfn_groups[pfn].add(group)
        actual_cross_generation = sum(
            max(0, len(groups) - 1) for groups in pfn_groups.values()
        )
        if actual_cross_generation:
            add_page_counter(counters, "actual_cross_generation_pfn_positions")
            add_page_counter(
                counters,
                "actual_cross_generation_pfn_copy_savings",
                actual_cross_generation,
            )

    for key in FIELDS.values():
        counters.setdefault(key, 0)
    return {
        "instance_count": len(instances),
        "groups": group_names,
        "page_size": PAGE_SIZE,
        "page_count": page_count,
        "instance_residency_pages": instance_residency,
        "counters_pages": counters,
        "counters_mib": {key: value * PAGE_SIZE / 2**20 for key, value in counters.items()},
    }


def analyze_frontier(sandboxes, branches, canonical_manifests, regions, lineage):
    descriptors = [memory_segments(vm.sandbox_id, regions, lineage) for vm in sandboxes]
    payload = {
        "regions": regions,
        "canonical_manifests": canonical_manifests,
        "instances": [
            {
                "label": branch["label"],
                "group": branch["group"],
                "source_index": branch["source_index"],
                "pid": descriptor["pid"],
                "segments": [
                    {
                        "start": segment["start"],
                        "length": segment["end"] - segment["start"],
                    }
                    for segment in descriptor["segments"]
                ],
            }
            for branch, descriptor in zip(branches, descriptors, strict=True)
        ],
    }
    with stopped_frontier(descriptors):
        return worker(payload)
