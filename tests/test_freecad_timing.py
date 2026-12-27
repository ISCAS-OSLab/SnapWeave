"""Exercise the recording scheduler without starting Cube."""
import base64
import json
import hashlib
from pathlib import Path
import runpy
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

HERE = Path(__file__).resolve().parents[1] / "examples/freecad"


class RecordingTimingTests(unittest.TestCase):
    def test_fast_only_removes_schedule_waits(self):
        api = MagicMock()
        api.Template.get.return_value = SimpleNamespace(memory_mb=4096, cpu_count=2000)
        vm = api.Sandbox.create.return_value
        vm.sandbox_id = "sandbox"
        vm.create_snapshot.return_value.snapshot_id = "snapshot"

        def command(text, **kwargs):
            data = "{}" if "/etc/default/locale" in text else base64.b64encode(b"png").decode()
            return SimpleNamespace(exit_code=0, stdout=data, stderr="")

        vm.commands.run.side_effect = command
        with patch.dict(sys.modules, cubesandbox=api), patch.object(sys, "path", sys.path.copy()):
            record = runpy.run_path(str(HERE / "record_replay.py"))["record"]
        for fast in (False, True):
            with self.subTest(fast=fast), tempfile.TemporaryDirectory() as directory:
                now = [0.]
                clock = SimpleNamespace(monotonic=lambda: now[0],
                                        sleep=lambda seconds: now.__setitem__(0, now[0]+seconds))
                cfg = json.loads((HERE / "task.json").read_bytes())
                cfg["uploads"] = []
                cfg["action_adaptations"] = {}
                data = "".join(json.dumps(dict(tool_call_ordinal=n, source_step=n,
                                               relative_start_seconds=float(n-1), command="pass")) + "\n"
                               for n in (1, 2)).encode()
                cfg["actions_sha256"] = hashlib.sha256(data).hexdigest()
                (Path(directory) / "opus-actions.jsonl").write_bytes(data)
                run = Path(directory) / "recording"
                vm.reset_mock()
                with patch.dict(record.__globals__, time=clock), patch.object(Path, "read_bytes", autospec=True, side_effect=self.reader(cfg)), patch("builtins.print"):
                    record("template", Path(directory), run, [1, 2], **({"fast": True} if fast else {}))
                manifest = json.loads((run / "run-manifest.json").read_text())
                self.assertEqual(manifest["recording_timing"], "fast" if fast else "recorded")
                self.assertEqual([row["completed_tool_calls"] for row in manifest["snapshots"]], [1, 2])
                self.assertEqual((run / "opus-actions.jsonl").read_bytes(), data)
                self.assertEqual(vm.create_snapshot.call_count, 2)
                self.assertTrue((run / "call-0002.png").exists())
                second = manifest["commands"][1]
                self.assertGreater(second["source_offset_seconds"], 0)
                self.assertEqual(now[0], 0 if fast else second["source_offset_seconds"])
                self.assertEqual(second["scheduled_offset_seconds"], None if fast else now[0])

    @staticmethod
    def reader(cfg):
        read = Path.read_bytes
        return lambda path: json.dumps(cfg).encode() if path.name == "task.json" else read(path)
