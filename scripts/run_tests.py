#!/usr/bin/env python3
"""Run numbered SnapWeave checks and save each check's output."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--source-only", action="store_true",
                        help="run source checks without the host module")
    parser.add_argument("--storage", type=Path, default=Path("/data/cubelet"))
    parser.add_argument("--temporary-swap", action="store_true",
                        help="let the CoW test temporarily enable 64 MiB of host swap")
    parser.add_argument("--output", type=Path, help="new directory for logs and summary")
    args = parser.parse_args()
    if args.source_only and args.temporary_swap:
        parser.error("--temporary-swap requires host tests")
    checks = [
        ("Artifact integrity", [sys.executable, "scripts/check_artifact.py"]),
        ("Unit tests", [sys.executable, "-m", "unittest", "discover", "-s", "tests"]),
        ("CubeAPI metadata", [sys.executable, "scripts/check_control_plane.py"]),
    ]
    if not args.source_only:
        checks.extend([
            ("Host prerequisites", [sys.executable, "scripts/doctor.py",
                                    "--require-module", "--storage", str(args.storage.resolve())]),
            ("Shared layout", [sys.executable, "scripts/validate_shared_layout.py", "--execute"]),
            ("Catalog lifecycle", [sys.executable, "scripts/validate_catalog_lifecycle.py",
                                   "--fixture-root", str(args.storage.resolve()),
                                   "--backend", "device", "--execute"]),
            ("Anonymous CoW swap", ["sh", "scripts/validate_cow_swap.sh", "--execute"] +
             (["--temporary-swap"] if args.temporary_swap else [])),
        ])
    if not args.execute:
        for number, (name, _) in enumerate(checks, 1):
            print(f"[{number:02d}/{len(checks):02d}] {name}")
        print("Use --execute to run. Host tests need root, an idle module and XFS storage.")
        return
    if not args.source_only and os.geteuid() != 0:
        parser.error("host tests require sudo")
    output = args.output or ROOT / "results" / (
        "tests-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ"))
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    print(f"Logs: {output}", flush=True)
    results = []
    for number, (name, command) in enumerate(checks, 1):
        prefix = f"[{number:02d}/{len(checks):02d}]"
        print(f"{prefix} RUN  {name}", flush=True)
        log = output / f"{number:02d}.log"
        with log.open("w") as stream:
            try:
                result = subprocess.run(command, cwd=ROOT, stdout=stream,
                                        stderr=subprocess.STDOUT,
                                        env=dict(os.environ, TMPDIR="/var/tmp"))
                returncode = result.returncode
            except OSError as error:
                stream.write(str(error) + "\n")
                returncode = 1
        status = "PASS" if returncode == 0 else "SKIP" if returncode == 77 else "FAIL"
        results.append(dict(number=number, name=name, status=status,
                            returncode=returncode, command=command, log=str(log)))
        print(f"{prefix} {status} {name}", flush=True)
        if status != "PASS":
            print(log.read_text()[-4000:], flush=True)
        (output / "summary.json").write_text(json.dumps(results, indent=2) + "\n")
    counts = {status: sum(row["status"] == status for row in results)
              for status in ("PASS", "FAIL", "SKIP")}
    print("Total " + "  ".join(f"{key}={value}" for key, value in counts.items()), flush=True)
    raise SystemExit(1 if counts["FAIL"] else 0)


if __name__ == "__main__":
    main()
