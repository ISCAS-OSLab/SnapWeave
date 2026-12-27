import importlib.util
from pathlib import Path
import sys
import unittest
from unittest.mock import patch


SOURCE = Path(__file__).resolve().parents[1] / "builder/build_manifest.py"
spec = importlib.util.spec_from_file_location("manifest_writeback_under_test", SOURCE)
manifest = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = manifest
spec.loader.exec_module(manifest)


class ManifestWritebackTests(unittest.TestCase):
    def test_sync_requested_before_extent_query(self):
        output = "File size of snapshot is 8192 (2 blocks of 4096 bytes)\n 0: 0.. 1: 100.. 101: 2: last,eof\n"
        with patch.object(manifest, "root_run", return_value=output) as run:
            block_size, extents = manifest.filefrag_extents(Path("snapshot"), 3)
        run.assert_called_once_with(["filefrag", "-s", "-v", "snapshot"], timeout=300)
        self.assertEqual(block_size, 4096)
        self.assertEqual(extents, [manifest.FileExtent(3, 0, 2, 100)])

    def test_single_page_unknown_address_is_not_sharing_evidence(self):
        output = "File size of snapshot is 4096 (1 blocks of 4096 bytes)\n 0: 0.. 0: 0.. 0: 0: unknown_loc,delalloc\n"
        with patch.object(manifest, "root_run", return_value=output):
            with self.assertRaisesRegex(RuntimeError, "after sync"):
                manifest.filefrag_extents(Path("snapshot"), 0)

    def test_unwritten_extent_is_rejected(self):
        output = "File size of snapshot is 4096 (1 blocks of 4096 bytes)\n 0: 0.. 0: 100.. 100: 1: unwritten\n"
        with patch.object(manifest, "root_run", return_value=output):
            with self.assertRaisesRegex(RuntimeError, "unsupported"):
                manifest.filefrag_extents(Path("snapshot"), 0)


if __name__ == "__main__":
    unittest.main()
