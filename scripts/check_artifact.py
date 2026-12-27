#!/usr/bin/env python3
"""Offline artifact verification; does not require sudo or running Cube."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prepared-cube", type=Path)
    args = parser.parse_args()
    paths = [*ROOT.glob("scripts/*.py"), *ROOT.glob("tools/*.py"), *ROOT.glob("tests/*.py"),
             *ROOT.glob("builder/*.py"), *ROOT.glob("code/lineage_catalog/*.py"), *(ROOT / "sdk/python/cubesandbox").glob("*.py")]
    paths.extend(ROOT.glob("examples/freecad/*.py"))
    for path in paths:
        compile(path.read_bytes(), str(path), "exec")
    lock = json.loads((ROOT / "provenance/source-lock.json").read_text())
    assert lock["base_commit"] == "a706c83e53b2dbe03b78985421d1612fbdb183e9"
    required_bridge = {"CubeAPI/src/services/sandboxes.rs",
        "CubeMaster/pkg/base/constants/constants.go", "CubeMaster/pkg/service/sandbox/util.go",
        "CubeMaster/pkg/service/sandbox/util_test.go",
        "CubeMaster/pkg/service/httpservice/cube/cubeboxutil.go",
        "CubeMaster/pkg/service/httpservice/cube/cubeboxutil_test.go",
        "CubeMaster/pkg/templatecenter/store.go", "CubeMaster/pkg/templatecenter/store_test.go"}
    assert required_bridge.issubset(lock["selected_cube_files"]), "incomplete metadata-to-annotation bridge"
    kernel_lock = json.loads((ROOT / "provenance/lineage-patch-lock.json").read_text())
    kernel_patch = (ROOT / "patches/lineage-patch.patch").read_text()
    assert hashlib.sha256(kernel_patch.encode()).hexdigest() == kernel_lock["patch_sha256"]
    rmap_header = ROOT / "code/kernel-rmap/include/linux/lineage_rmap.h"
    api_pattern = r"^#define\s+LINEAGE_FILE_RMAP_API\s+(\d+)\s*$"
    header_api = re.search(api_pattern, rmap_header.read_text(), re.M)
    patch_api = re.search(r"^\+" + api_pattern[1:], kernel_patch, re.M)
    assert kernel_lock["experimental"], "expected the experimental rmap kernel patch"
    assert header_api and int(header_api[1]) == kernel_lock["api"], "rmap header API differs from its lock"
    assert patch_api and patch_api[1] == header_api[1], "rmap patch API differs from its header"
    assert set(re.findall(r"^diff --git a/(\S+) b/", kernel_patch, re.M)) == set(kernel_lock["files"])
    for name in ("include/linux/lineage_rmap.h", "mm/lineage_rmap.c"):
        assert hashlib.sha256((ROOT / "code/kernel-rmap" / name).read_bytes()).hexdigest() == kernel_lock["files"][name]["artifact_sha256"]
    for name, record in lock["copied_files"].items():
        assert hashlib.sha256((ROOT / name).read_bytes()).hexdigest() == record["artifact_sha256"], name
    example = ROOT / "examples/freecad"
    task = json.loads((example / "task.json").read_text())
    assert re.fullmatch(r"[0-9a-f]{64}", task["actions_sha256"])
    assert not (example / "opus-actions.jsonl").exists(), "Store the trajectory in the local assets directory"
    for name, checksum in lock["sdk_files"].items():
        assert hashlib.sha256((ROOT/name).read_bytes()).hexdigest() == checksum, name
    if args.prepared_cube:
        actual = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=args.prepared_cube, text=True).strip()
        assert actual == lock["base_commit"], "prepared Cube does not match the pinned development baseline"
    for name, record in lock["selected_cube_files"].items():
        path = ROOT / "code/cube-overlay" / name
        assert hashlib.sha256(path.read_bytes()).hexdigest() == record["artifact_sha256"], name
        assert not any(s in path.read_text() for s in ("CheckpointRebind", "checkpoint_reclaim", "device_backed_regions")), name
        if args.prepared_cube:
            assert (args.prepared_cube/name).read_bytes() == path.read_bytes(), name
    for path in ROOT.glob("scripts/*.sh"):
        subprocess.run(["bash", "-n", str(path)], check=True)
    print(f"PASS: {len(paths)} Python sources, {len(lock['selected_cube_files'])} selected Cube files.")


if __name__ == "__main__": main()
