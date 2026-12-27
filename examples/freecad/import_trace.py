#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Prepare the verified task 103 replay input from a local OSWorld trajectory."""
import argparse
from datetime import datetime
import hashlib
import json
from pathlib import Path
import zipfile

HERE = Path(__file__).resolve().parent
SUFFIX = "/claude-opus-4-7/tasks/103/traj.jsonl"


def read_trace(source):
    if not zipfile.is_zipfile(source):
        return source.read_bytes()
    with zipfile.ZipFile(source) as archive:
        matches = [entry for entry in archive.infolist() if ("/" + entry.filename).endswith(SUFFIX)]
        if len(matches) != 1:
            raise ValueError("Expected one Opus task 103 traj.jsonl in the archive")
        return archive.read(matches[0])


def convert(raw):
    rows = []
    for line in raw.splitlines():
        step = json.loads(line)
        action = step["action"]
        if not isinstance(action, dict) or action.get("action_type") != "tool_use":
            continue
        timestamp = step["action_timestamp"]
        when = datetime.strptime(timestamp, "%Y%m%d@%H%M%S%f")
        if not rows:
            start = when
        ordinal = len(rows) + 1
        row = dict(tool_call_ordinal=ordinal, source_step=step["step_num"],
                   source_action_timestamp=timestamp, relative_start_seconds=(when-start).total_seconds(),
                   command=action["command"], tool_name=action["name"], tool_input=action["input"],
                   tool_call_id=action["id"], snapshot_candidate_after_call=ordinal % 20 == 0)
        rows.append(json.dumps(row, ensure_ascii=False) + "\n")
    return "".join(rows).encode()


def prepare(source, assets):
    data = convert(read_trace(source))
    expected = json.loads((HERE / "task.json").read_bytes())["actions_sha256"]
    if hashlib.sha256(data).hexdigest() != expected:
        raise ValueError("Unexpected trace. Use task 103 from results_opus4.7_500steps.zip")
    assets.mkdir(parents=True, exist_ok=True)
    output = assets / "opus-actions.jsonl"
    if output.exists() and output.read_bytes() == data:
        return output
    with output.open("xb") as stream:
        stream.write(data)
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Opus 500-step ZIP or task 103 traj.jsonl")
    parser.add_argument("assets", type=Path, help="Local task_103 directory with drawing.pdf and ref.jpg")
    args = parser.parse_args()
    print(prepare(args.source, args.assets))
