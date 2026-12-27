#!/usr/bin/env python3
"""Create the FreeCAD template, record three checkpoints, or measure live sharing."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import time

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parents[1] / "builder"), str(HERE.parents[1] / "sdk/python")]
from cubesandbox import Template
from record_replay import digest, record as record_checkpoints


CHECKPOINT_CALLS = (120, 140, 180)

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="stage", required=True)
    template = commands.add_parser("template")
    template.add_argument("image", help="OCI image accessible to the Cube node")
    record = commands.add_parser("record")
    record.add_argument("template_id")
    record.add_argument("assets", type=Path, help="directory containing task 103 drawing.pdf and ref.jpg")
    record.add_argument("output", type=Path, help="new directory for this recording")
    record.add_argument("--fast", action="store_true",
                        help="Skip inter-call scheduling waits during recording only")
    sharing = commands.add_parser("measure")
    sharing.add_argument("recording", type=Path)
    sharing.add_argument("--catalog-parent", type=Path, required=True)
    sharing.add_argument("--output", type=Path, required=True, help="New JSON results file")
    args = parser.parse_args()
    if args.stage == "template":
        job = Template.build(image=args.image, cpu_count=2000, memory_mb=4096,
                             writable_layer_size="4G", exposed_ports=[49983], probe_port=49983)
        print(f"Template {job.template_id}, build {job.build_id}", flush=True)
        deadline = time.monotonic() + 3600
        while job.status.lower() != "ready":
            if job.status.lower() in {"failed", "failure", "error", "cancelled", "canceled"}:
                raise RuntimeError(f"Template build {job.status}: {job.error_message or job.message}")
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Build still pending: {job.template_id}")
            time.sleep(5)
            job = Template.get_build_status(job.template_id, job.build_id)
        print(job.template_id)
        return
    if args.stage == "record":
        record_checkpoints(args.template_id, args.assets, args.output, CHECKPOINT_CALLS, fast=args.fast)
        return

    if os.geteuid():
        parser.error("measure requires root to read host PFNs")
    manifest = args.recording / "run-manifest.json"
    if not manifest.exists():
        manifest, = args.recording.glob("*/run-manifest.json")
    run = json.loads(manifest.read_bytes())
    print("Recording timing:", run.get("recording_timing", "recorded"),
          "| Replay timing: recorded", flush=True)
    config_path = manifest.parent/"frozen-task-config.json"
    if run["status"] not in {"complete", "validation_complete"} or digest(config_path) != run["task_config_sha256"]:
        raise ValueError("Expected a successful recording with its frozen configuration")
    cfg = json.loads(config_path.read_bytes())
    actions_path = manifest.parent / "opus-actions.jsonl"
    if not actions_path.is_file():
        actions_path = args.recording.parent / "assets/task_103/opus-actions.jsonl"
    if not actions_path.is_file():
        parser.error("Prepare the local task 103 trajectory with examples/freecad/import_trace.py")
    trace = actions_path.read_bytes()
    if hashlib.sha256(trace).hexdigest() != run["actions_sha256"]:
        raise ValueError("Recorded tool calls have changed")
    actions = [json.loads(line) for line in trace.splitlines()]
    if args.output.exists():
        parser.error("Choose a new results file")
    if run["actions_sha256"] != cfg["actions_sha256"]:
        raise ValueError("Recording and replay trajectories differ")
    from run_scaled_three_generation_replay import measure
    run["desktop_checkpoint_frontier"] = list(CHECKPOINT_CALLS)
    trajectory = dict(config=cfg, actions=actions, locale=run["image_session_locale"])
    measure(run, trajectory, args.catalog_parent, args.output)


if __name__ == "__main__":
    main()
