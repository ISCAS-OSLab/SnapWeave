"""Three cold-cache restores of the FreeCAD frontier, one per mapping mode."""
from __future__ import annotations

import concurrent.futures
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from typing import Any

import httpx
from cubesandbox import Sandbox
import build_manifest as reflink
import memory_accounting as memory
from measurement_adapter import build_desktop_groups, flatten_desktop_actions, replay_desktop_branch
from resident_sharing_funnel import analyze_frontier, FIELDS, vmm_pid_pattern


def build_self_manifest(
    source_files: list[Path],
    target_index: int,
    regions: list[dict[str, int]],
) -> dict[str, Any]:
    """Use SnapWeave while resolving every GPA to the target's own inode."""
    return reflink.attach_lookup_indices({
        "format": "reflink-folio/v1",
        "mapping_mode": "reflink-folio",
        # Keep the source table identical to the canonical manifest. Only the
        # selected default and the absence of overlays differ.
        "sources": [{"path": str(path)} for path in source_files],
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
        "overlays": [],
    })


def create_instance(
    snapshot_id: str,
    *,
    manifest: Path | None,
    timeout: int,
) -> tuple[Sandbox, float]:
    started = time.perf_counter()
    metadata = {}
    if manifest is not None:
        metadata["cube.vm.snapshot.lineage_manifest_url"] = str(manifest)
    sandbox = Sandbox.create(
        template=snapshot_id,
        timeout=timeout,
        metadata=metadata or None,
    )
    return sandbox, time.perf_counter() - started


def wait_for_command_ready(sandbox: Sandbox, *, timeout: float = 120) -> float:
    """Probe envd before releasing the common replay barrier."""
    started = time.perf_counter()
    deadline = started + timeout
    last_error: Exception | None = None
    while time.perf_counter() < deadline:
        try:
            result = sandbox.commands.run("true", timeout=30)
            if result.exit_code != 0:
                raise RuntimeError(
                    f"envd probe failed: exit={result.exit_code} stderr={result.stderr!r}"
                )
            return time.perf_counter() - started
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            last_error = exc
        except RuntimeError as exc:
            if "connection refused" not in str(exc).lower():
                raise
            last_error = exc
        time.sleep(0.25)
    raise RuntimeError(
        f"envd command service did not become ready for {sandbox.sandbox_id} within "
        f"{timeout}s; last error: {last_error}"
    )


def expand_branches(groups: list[dict[str, Any]], replicas: int) -> list[dict[str, Any]]:
    branches: list[dict[str, Any]] = []
    for group in groups:
        for replica in range(replicas):
            branches.append(
                {
                    "label": f"{group['label']}-r{replica}",
                    "group": group["label"],
                    "replica": replica,
                    "source_index": group["source_index"],
                    "snapshot_id": group["source_id"],
                    "commands": group["commands"],
                }
            )
    return branches


def create_one(
    index: int,
    branch: dict[str, Any],
    manifest: Path | None,
    timeout: int,
) -> tuple[int, Sandbox, dict[str, Any]]:
    sandbox, elapsed = create_instance(
        branch["snapshot_id"], manifest=manifest, timeout=timeout
    )
    return (
        index,
        sandbox,
        {
            "label": branch["label"],
            "group": branch["group"],
            "snapshot_id": branch["snapshot_id"],
            "sandbox_id": sandbox.sandbox_id,
            "restore_seconds": elapsed,
            "ready_seconds": None,
        },
    )


def concurrent_frontier_create(
    mode: str,
    branches: list[dict[str, Any]],
    manifest_by_source: list[Path] | None,
    timeout: int,
) -> tuple[list[Sandbox], list[dict[str, Any]], float, float]:
    count = len(branches)
    sandboxes: list[Sandbox | None] = [None] * count
    records: list[dict[str, Any] | None] = [None] * count
    created_all: list[Sandbox] = []
    created_lock = threading.Lock()

    def worker(
        index: int, branch: dict[str, Any], manifest: Path | None
    ) -> tuple[int, Sandbox, dict[str, Any]]:
        result = create_one(index, branch, manifest, timeout)
        with created_lock:
            created_all.append(result[1])
        return result

    started = time.monotonic()
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=count) as executor:
            futures = [
                executor.submit(
                    worker,
                    index,
                    branch,
                    (
                        manifest_by_source[int(branch["source_index"])]
                        if manifest_by_source is not None
                        else None
                    ),
                )
                for index, branch in enumerate(branches)
            ]
            for future in concurrent.futures.as_completed(futures):
                index, sandbox, record = future.result()
                sandboxes[index] = sandbox
                records[index] = record
                print(
                    f"{mode}: restored {record['label']} {sandbox.sandbox_id} "
                    f"({record['restore_seconds']:.3f}s)",
                    flush=True,
                )
        restore_makespan = time.monotonic() - started

        ready_started = time.monotonic()
        with concurrent.futures.ThreadPoolExecutor(max_workers=count) as executor:
            future_to_index = {
                executor.submit(wait_for_command_ready, sandbox): index
                for index, sandbox in enumerate(sandboxes)
                if sandbox is not None
            }
            for future in concurrent.futures.as_completed(future_to_index):
                index = future_to_index[future]
                ready_seconds = future.result()
                assert records[index] is not None
                records[index]["ready_seconds"] = ready_seconds
                print(
                    f"{mode}: ready {records[index]['label']} "
                    f"({ready_seconds:.3f}s)",
                    flush=True,
                )
        ready_makespan = time.monotonic() - ready_started
        return (
            [sandbox for sandbox in sandboxes if sandbox is not None],
            [record for record in records if record is not None],
            restore_makespan,
            ready_makespan,
        )
    except BaseException:
        for sandbox in created_all:
            try:
                sandbox.kill()
            except Exception:
                pass
        raise


def replay_frontier(sandboxes, branches, batch_started, args, *, sample):
    start_event = threading.Event()

    def replay_one(sandbox, branch):
        result = replay_desktop_branch(
            sandbox, branch, start_event, args.time_scale, args.command_timeout)
        result["batch_finish_offset_seconds"] = time.monotonic() - batch_started
        return result

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(branches)) as executor:
        try:
            futures = [executor.submit(replay_one, sandbox, branch)
                       for sandbox, branch in zip(sandboxes, branches, strict=True)]
            started = time.monotonic()
        finally:
            start_event.set()
        if sample is not None:
            pending = set(futures)
            while pending:
                _, pending = concurrent.futures.wait(pending, timeout=args.sample_interval)
                if pending:
                    sample()
        return started - batch_started, [future.result() for future in futures]


def kill_and_verify(sandbox: Sandbox, attempts: int = 3) -> bool:
    """Treat an API timeout as success when the local VMM already vanished."""
    pattern = vmm_pid_pattern(sandbox.sandbox_id)
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            sandbox.kill()
            return True
        except Exception as error:
            last_error = error
            probe = subprocess.run(["pgrep", "-f", pattern], text=True, capture_output=True)
            if not any(line.strip().isdigit() for line in probe.stdout.splitlines()):
                print(
                    f"cleanup response warning {sandbox.sandbox_id}: {error}; "
                    "VMM is gone, treating cleanup as successful",
                    file=sys.stderr,
                )
                return True
            if attempt < attempts:
                time.sleep(1.0)
    print(
        f"cleanup warning {sandbox.sandbox_id} after {attempts} attempts: "
        f"{last_error}; VMM is still present",
        file=sys.stderr,
    )
    return False



def drop_host_page_cache():
    subprocess.run(["bash", "-ec", "sync; echo 3 > /proc/sys/vm/drop_caches"],
                   check=True, timeout=120)


def measure(run, trajectory, catalog_parent, output):
    params = Path("/sys/module/snapweave/parameters")
    policy = {"disable_readahead": "N", "enable_map_pages": "Y",
              "enable_run_readahead": "N", "enable_native_run_readahead": "Y"}
    for name, value in policy.items():
        if (params / name).read_text().strip() != value:
            raise RuntimeError(f"Expected {name}={value}")
    groups = build_desktop_groups(run, flatten_desktop_actions(trajectory), 20)
    branches = expand_branches(groups, 1)
    args = SimpleNamespace(time_scale=1, command_timeout=600, sample_interval=2)
    source_files = [reflink.snapshot_memory_file(group["source_id"]) for group in groups]
    canonical_by_source, catalog = reflink.build_cohort(
        source_files, low_memory_mib=3072, mmio_gap_mib=1024)
    regions = catalog["regions"]
    with tempfile.TemporaryDirectory(dir=catalog_parent) as directory:
        work = Path(directory).resolve()
        self_manifests, canonical_manifests = [], []
        for index, (group, source_file) in enumerate(zip(groups, source_files, strict=True)):
            self_path = work / f"{group['label']}-own.json"
            canonical_path = work / f"{group['label']}-shared.json"
            reflink.write_manifest(self_path, build_self_manifest(source_files, index, regions))
            reflink.write_manifest(canonical_path, canonical_by_source[source_file.resolve()])
            self_manifests.append(self_path)
            canonical_manifests.append(canonical_path)

        manifests = {"Cube": None, "Own-source": self_manifests, "SnapWeave": canonical_manifests}
        result = dict(recording_timing=run.get("recording_timing", "recorded"),
                      time_scale=1, sample_interval_seconds=args.sample_interval,
                  commands_per_instance=20, drop_caches_before_mode=True,
                      order=list(manifests), policy=policy, modes={})
        for mode, plans in manifests.items():
            print(f"{mode}: dropping host page cache before restore", flush=True)
            drop_host_page_cache()
            baseline = memory.cold_baseline(source_files)
            batch_started = time.monotonic()
            vms, restores, _, _ = concurrent_frontier_create(mode, branches, plans, 7200)
            try:
                samples = []
                experiment_started = time.monotonic()

                def take_sample():
                    samples.append(dict(elapsed_seconds=time.monotonic() - experiment_started,
                                        host_memory=memory.host_sample(source_files)))

                take_sample()
                _, replays = replay_frontier(vms, branches, batch_started, args, sample=take_sample)
                take_sample()
                summary = memory.extra_summary(samples, baseline)
                footprint = summary["parent_cgroup_current_delta"]
                print(f"{mode}: parent cgroup above baseline (MiB): "
                      f"mean={footprint['time_weighted_mean_mib']:.2f} "
                      f"final={footprint['final_mib']:.2f}", flush=True)
                print(f"{mode}: freezing {len(vms)} VMMs for PFN scan", flush=True)
                scan = analyze_frontier(vms, branches, canonical_manifests, regions, plans is not None)
                result["modes"][mode] = dict(restores=restores, replays=replays,
                                            samples=samples, host_memory_baseline=baseline,
                                            host_memory_summary=summary, resident_sharing_funnel=scan)
                if mode != "Cube":
                    cube = result["modes"]["Cube"]["host_memory_summary"]["parent_cgroup_current_delta"]
                    savings = memory.savings_vs_cube(cube, footprint)
                    result["modes"][mode]["savings_vs_cube_percent"] = savings
                    for key, label in (("time_weighted_mean", "mean"), ("final", "final")):
                        value = "n/a" if savings[key] is None else f"{savings[key]:.2f}%"
                        print(f"{mode}: {label} footprint reduction vs Cube: {value}", flush=True)
                output.write_text(json.dumps(result, indent=2) + "\n")
                print(mode + ": " + " ".join(
                    f"{name}={scan['counters_mib'][key]:.2f}" for name, key in FIELDS.items()
                ) + " MiB", flush=True)
            finally:
                failures = [vm.sandbox_id for vm in vms if not kill_and_verify(vm)]
                if failures:
                    raise RuntimeError(f"Cleanup failed: {failures}")
