"""Exercise the FreeCAD measurement sequence with no host or VM operations."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
HERE = ROOT / "examples/freecad"
with patch.object(sys, "path", [str(HERE), str(ROOT / "builder"), *sys.path]), \
     patch.dict(sys.modules, cubesandbox=MagicMock(), httpx=MagicMock()):
    import run_scaled_three_generation_replay as runner


class FreeCADExperimentTests(unittest.TestCase):
    def test_paper_windows_and_cache_order(self):
        checkpoints = [120, 140, 180]
        run = dict(desktop_checkpoint_frontier=checkpoints, snapshots=[
            dict(status="ok", completed_tool_calls=n, snapshot_id=f"snap-{n}") for n in checkpoints
        ])
        trajectory = dict(config={"action_adaptations": {}, "input_patch": ""},
                          actions=[dict(tool_call_ordinal=n, relative_start_seconds=float(n), command="pass")
                                   for n in range(1, 201)], locale={})
        events = []
        vms = [MagicMock() for _ in checkpoints]

        def host_sample(sources):
            events.append("sample")
            return dict(parent_cgroup=dict(memory_current=len(events) * 2**20),
                        sources={}, source_cache_bytes=0, host_nonfree_bytes=0)

        def create(mode, branches, plans, timeout):
            events.append(mode)
            for n, branch in zip(checkpoints, branches, strict=True):
                self.assertEqual(branch["snapshot_id"], f"snap-{n}")
                self.assertEqual([cmd["desktop_source_call"] for cmd in branch["commands"]],
                                 list(range(n+1, n+21)))
            if mode == "Cube":
                self.assertIsNone(plans)
            else:
                self.assertTrue(all(("own" if mode == "Own-source" else "shared") in p.name for p in plans))
            return vms, [], 0, 0

        def scan(vms, branches, paths, regions, shared):
            events.append("scan")
            self.assertTrue(all("shared" in path.name for path in paths))
            return dict(counters_mib={k: 0 for k in runner.FIELDS.values()})

        def read(path, *args, **kwargs):
            return "Y" if path.name in {"enable_map_pages", "enable_native_run_readahead"} else "N"

        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            output = base / "result.json"
            with patch.object(Path, "read_text", read), \
                 patch.object(runner.memory, "host_sample", host_sample), \
                 patch.object(runner, "reflink") as builder, \
                 patch.object(runner, "drop_host_page_cache", side_effect=lambda: events.append("drop")), \
                 patch.object(runner, "concurrent_frontier_create", create), \
                 patch.object(runner, "replay_frontier", return_value=(0, [])), \
                 patch.object(runner, "analyze_frontier", scan), \
                 patch.object(runner, "kill_and_verify", side_effect=lambda vm: events.append("kill") or True), \
                 patch("builtins.print"):
                builder.snapshot_memory_file.side_effect = lambda target: base / target
                builder.build_cohort.return_value = ({base / f"snap-{n}": {} for n in checkpoints}, {"regions": []})
                runner.measure(run, trajectory, base, output)
            order = ["Cube", "Own-source", "SnapWeave"]
            result = json.loads(output.read_text())
            self.assertEqual(result["order"], order)
            self.assertEqual(result["sample_interval_seconds"], 2)
            self.assertEqual(events, [e for mode in order for e in
                             ["drop", "sample", mode, "sample", "sample", "scan", "kill", "kill", "kill"]])
            for mode in order:
                item = result["modes"][mode]
                self.assertEqual(len(item["samples"]), 2)
                self.assertEqual(item["host_memory_summary"]["parent_cgroup_current_delta"]["final_mib"], 3)
                if mode != "Cube":
                    self.assertEqual(item["savings_vs_cube_percent"]["final"], 0)

    def test_weighted_footprint(self):
        def host(mib):
            return dict(parent_cgroup=dict(memory_current=mib * 2**20),
                        source_cache_bytes=0, host_nonfree_bytes=0)

        samples = [dict(elapsed_seconds=t, host_memory=host(mib))
                   for t, mib in [(0, 100), (2, 140), (5, 120)]]
        row = runner.memory.extra_summary(samples, host(100))["parent_cgroup_current_delta"]
        self.assertEqual(row["time_weighted_mean_mib"], 26)
        self.assertEqual(row["final_mib"], 20)
        cube = dict(time_weighted_mean_mib=40, final_mib=0)
        savings = runner.memory.savings_vs_cube(cube, row)
        self.assertEqual(savings["time_weighted_mean"], 35)
        self.assertIsNone(savings["final"])

    def test_warm_snapshot_rejected(self):
        state = dict(sources={"snapshot": dict(resident_pages=1)})
        with patch.object(runner.memory, "host_sample", return_value=state):
            with self.assertRaisesRegex(RuntimeError, "not cold"):
                runner.memory.cold_baseline(["snapshot"])

    def test_poll_during_replay(self):
        calls = []
        with patch.object(runner, "replay_desktop_branch", return_value={}), \
             patch.object(runner.concurrent.futures, "wait", side_effect=[(set(), {1}), ({1}, set())]) as wait:
            args = runner.SimpleNamespace(sample_interval=2, time_scale=1, command_timeout=600)
            runner.replay_frontier([None], [None], 0, args, sample=lambda: calls.append("sample"))
        self.assertEqual(calls, ["sample"])
        self.assertEqual(wait.call_args.kwargs["timeout"], 2)
