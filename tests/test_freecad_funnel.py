"""Endpoint accounting tests with synthetic pagemap entries."""
import json
from pathlib import Path
import signal
import sys
import tempfile
import unittest
from unittest.mock import patch, call

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, "path", [str(ROOT / "examples/freecad"), str(ROOT / "builder"), *sys.path]):
    import resident_sharing_funnel as pfn


class FunnelTests(unittest.TestCase):
    def scan(self, entries):
        page = pfn.PAGE_SIZE
        regions = [{"gpa": 0, "length": 2*page}, {"gpa": 4*page, "length": page}]
        manifest = {
            "regions": [dict(r, default={"source": 0, "source_offset": i*2*page})
                        for i, r in enumerate(regions)],
            "overlays": [],
            "sources": [{"path": "shared"}, {"path": "private"}],
        }
        with tempfile.TemporaryDirectory() as tmp:
            paths = []
            for i in range(3):
                path = Path(tmp) / f"{i}.json"
                if i == 2:
                    manifest["overlays"] = [dict(gpa=4*page, length=page, source=1, source_offset=0)]
                path.write_text(json.dumps(manifest))
                paths.append(path)
            instances = [dict(group=str(i), source_index=i, pid=i, segments=[]) for i in range(3)]
            with patch.object(pfn, "read_pagemap", side_effect=entries):
                return pfn.worker(dict(regions=regions, canonical_manifests=paths, instances=instances))

    def test_guest_position_and_private_writes(self):
        f = pfn.PRESENT | pfn.FILE_PAGE
        a = pfn.PRESENT
        # PFN 8 occurs at different GPAs. PFN 7 is jointly resident at one GPA.
        result = self.scan([[f|7, f|8, f|9], [f|7, a|10, f|11], [f|7, 0, f|8]])
        pages = result["counters_pages"]
        self.assertEqual([pages[key] for key in pfn.FIELDS.values()], [5, 4, 3, 2])
        self.assertEqual(result["instance_residency_pages"][1]["anonymous"], 1)
        self.assertEqual(result["counters_mib"][pfn.FIELDS["A"]], 2*pfn.PAGE_SIZE/2**20)

    def test_actual_includes_resident_anonymous_pfn(self):
        a = pfn.PRESENT | 12
        result = self.scan([[a, 0, 0], [a, 0, 0], [0, 0, 0]])
        pages = result["counters_pages"]
        self.assertEqual([pages[key] for key in pfn.FIELDS.values()], [5, 1, 0, 1])

    def test_hidden_pfns_fail(self):
        with self.assertRaisesRegex(RuntimeError, "no visible PFN"):
            self.scan([[pfn.PRESENT, 0, 0]] * 3)

    def test_partial_stop_is_reversed(self):
        with patch.object(pfn.os, "kill", side_effect=[None, ProcessLookupError(), None]) as kill:
            with self.assertRaises(ProcessLookupError), pfn.stopped_frontier([{"pid": 2}, {"pid": 3}]):
                self.fail("A partial frontier must not be scanned")
            self.assertEqual(kill.call_args_list, [call(2, signal.SIGSTOP), call(3, signal.SIGSTOP),
                                                   call(2, signal.SIGCONT)])

    def test_packed_order_uses_regions(self):
        maps = [dict(start=100, end=110, path="/dev/snapweave"),
                dict(start=200, end=230, path="/dev/snapweave")]
        with patch.object(pfn, "vmm_pid", return_value=4), patch.object(pfn, "proc_maps", return_value=maps):
            result = pfn.memory_segments("vm", [{"length": 30}, {"length": 10}], True)
        self.assertEqual([row["start"] for row in result["segments"]], [200, 100])
