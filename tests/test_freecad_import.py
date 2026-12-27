# SPDX-License-Identifier: Apache-2.0
"""Test local OSWorld import without downloading or executing the dataset."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "examples/freecad"), *sys.path]):
    import import_trace


class TraceTests(unittest.TestCase):
    def test_preserves_timing_and_skips_non_tool_steps(self):
        def step(n):
            return dict(step_num=n, action_timestamp=f"20260101@00000{n}000000",
                        action=dict(name="computer", action_type="tool_use", command="pass",
                                    id=str(n), input={}, raw_response="excluded"))
        data = "\n".join(map(json.dumps, [step(1), {"action": "ASK_USER"}, step(3)])).encode()
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "test.zip"
            with zipfile.ZipFile(archive, "w") as out:
                out.writestr("prefix" + import_trace.SUFFIX, data)
                out.writestr("other/tasks/103/traj.jsonl", b"ignored")
            raw = import_trace.read_trace(archive)
            self.assertEqual(raw, data)
            rows = list(map(json.loads, import_trace.convert(raw).splitlines()))
            self.assertEqual([(r["tool_call_ordinal"], r["source_step"], r["relative_start_seconds"])
                              for r in rows], [(1, 1, 0), (2, 3, 2)])
            self.assertNotIn("raw_response", rows[0])

    def test_rejects_wrong_trace_without_overwriting(self):
        with tempfile.TemporaryDirectory() as tmp:
            assets = Path(tmp)
            source = assets / "traj.jsonl"
            source.write_text('{"action":"ASK_USER"}')
            existing = assets / "opus-actions.jsonl"
            existing.write_text("keep")
            with self.assertRaisesRegex(ValueError, "Unexpected trace"):
                import_trace.prepare(source, assets)
            self.assertEqual(existing.read_text(), "keep")
