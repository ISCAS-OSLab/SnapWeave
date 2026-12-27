#!/usr/bin/env python3
"""Compile the exact CubeAPI metadata helper and its native Rust unit tests.

The isolated harness needs only rustc/std, not external services or Cargo
dependencies. A complete CubeAPI build remains a separate integration check.
"""
import argparse
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def rust_block(text, marker):
    start = text.index(marker)
    opening = text.index("{", start)
    depth = 1
    end = opening + 1
    while depth:
        if text[end] == "{": depth += 1
        elif text[end] == "}": depth -= 1
        end += 1
    return text[start:end]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cube-source", type=Path, default=ROOT / "code/cube-overlay")
    parser.add_argument("--rustc", default="rustc")
    args = parser.parse_args()
    text = (args.cube_source / "CubeAPI/src/services/sandboxes.rs").read_text()
    if text.count("promote_lineage_metadata(&mut meta, &mut annotations);") != 1:
        raise SystemExit("metadata helper is not connected to the create request path")
    harness = "use std::collections::HashMap;\n" + rust_block(text, "fn promote_lineage_metadata(")
    harness += "\n#[cfg(test)]\n" + rust_block(text, "mod lineage_metadata_tests {") + "\n"
    with tempfile.TemporaryDirectory(prefix="lineage-api-test-") as directory:
        source = Path(directory) / "metadata.rs"
        binary = Path(directory) / "metadata-tests"
        source.write_text(harness)
        subprocess.run([args.rustc, "--edition=2021", "--test", str(source), "-o", str(binary)], check=True, timeout=60)
        subprocess.run([str(binary), "--nocapture"], check=True, timeout=30)


if __name__ == "__main__": main()
