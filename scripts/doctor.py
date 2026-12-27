#!/usr/bin/env python3
"""Read-only preflight: no API call, cache drop, module load, or process kill."""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess


def inspect(storage, require_module):
    checks = []
    def add(name, passed, detail): checks.append({"name": name, "passed": bool(passed), "detail": detail})
    add("architecture", platform.machine() == "x86_64", platform.machine())
    add("page-size", os.sysconf("SC_PAGE_SIZE") == 4096, os.sysconf("SC_PAGE_SIZE"))
    add("KVM-present", Path("/dev/kvm").exists(), "KVM device; permissions are checked during deployment")
    add("cgroup-v2", Path("/sys/fs/cgroup/cgroup.controllers").exists(), "memory controller required")
    for name in ("gcc", "make", "filefrag", "xfs_io", "findmnt", "docker"):
        add(name, shutil.which(name) is not None, shutil.which(name))
    for name in ("cubesandbox", "httpx"):
        add("python:"+name, importlib.util.find_spec(name) is not None, "import availability")
    try:
        mount = subprocess.check_output(["findmnt", "-n", "-o", "FSTYPE", "-T", storage], text=True).strip()
        add("XFS-storage", mount == "xfs", {"path": storage, "filesystem": mount})
    except (OSError, subprocess.CalledProcessError): add("XFS-storage", False, storage)
    if require_module:
        device = Path("/dev/snapweave")
        add("snapweave-device", device.is_char_device(), str(device))
        for name, expected in (("disable_readahead", "N"), ("enable_map_pages", "Y"), ("enable_file_rmap", "Y")):
            path = Path("/sys/module/snapweave/parameters") / name
            actual = path.read_text().strip() if path.exists() else "unloaded"
            add(name, actual == expected, actual)
        ref = Path("/sys/module/snapweave/refcnt")
        value = ref.read_text().strip() if ref.exists() else "unloaded"
        add("no-active-lineage-mappings", value == "0", value)
    return checks


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--storage", default="/data/cubelet")
    parser.add_argument("--require-module", action="store_true")
    args = parser.parse_args()
    checks = inspect(args.storage, args.require_module)
    print(json.dumps(checks, indent=2))
    raise SystemExit(0 if all(c["passed"] for c in checks) else 1)
