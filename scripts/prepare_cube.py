#!/usr/bin/env python3
"""Fetch the pinned clean Cube base and apply only the artifact's patch."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess

ROOT = Path(__file__).resolve().parents[1]
LOCK = json.loads((ROOT / "provenance/source-lock.json").read_text())


def run(*args, cwd=None):
    return subprocess.run(args, cwd=cwd, check=True, text=True, capture_output=False)


def prepare(destination: Path, local_repo: Path | None):
    if destination.exists():
        raise SystemExit(f"Refusing to overwrite {destination}; select a fresh --destination.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    source = str(local_repo.resolve()) if local_repo else LOCK["upstream"]
    command = ["git", "clone", "--no-checkout"]
    command += ["--no-hardlinks"] if local_repo else ["--filter=blob:none"]
    run(*command, source, str(destination))
    present = subprocess.run(["git", "cat-file", "-e", LOCK["base_commit"]+"^{commit}"], cwd=destination, capture_output=True)
    if present.returncode:
        run("git", "fetch", "origin", LOCK["base_commit"], cwd=destination)
    run("git", "checkout", "--detach", LOCK["base_commit"], cwd=destination)
    if LOCK.get("base_tag"):
        tag_commit = subprocess.check_output(["git", "rev-parse", LOCK["base_tag"]+"^{commit}"], cwd=destination, text=True).strip()
        if tag_commit != LOCK["base_commit"]:
            raise SystemExit("Release tag does not match pinned base commit")
    patch = ROOT / "patches/snapweave-cube.patch"
    run("git", "apply", "--check", str(patch), cwd=destination)
    run("git", "apply", str(patch), cwd=destination)
    for relative, info in LOCK["selected_cube_files"].items():
        actual = hashlib.sha256((destination/relative).read_bytes()).hexdigest()
        assert actual == info["artifact_sha256"], f"patch/overlay mismatch: {relative}"
    shutil.copytree(ROOT / "code/snapweave", destination / "snapweave",
        ignore=shutil.ignore_patterns("*.o", "*.ko", "*.mod", "*.mod.c", ".*.cmd",
            "Module.symvers", "modules.order", "snapweave_test", "test_ra_window", "__pycache__"))
    (destination/"ARTIFACT-PROVENANCE.json").write_text(json.dumps({
        "base_commit": LOCK["base_commit"], "patch_sha256": hashlib.sha256(patch.read_bytes()).hexdigest()}, indent=2)+"\n")
    print(f"Prepared filtered Cube source: {destination}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--destination", type=Path, default=ROOT / "_work/CubeSandbox")
    parser.add_argument("--local-repo", type=Path, help="offline clone of a repository containing the pinned commit")
    args = parser.parse_args()
    prepare(args.destination.resolve(), args.local_repo)
