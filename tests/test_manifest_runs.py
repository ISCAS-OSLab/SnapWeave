import importlib.util
from pathlib import Path
import unittest

path = Path(__file__).resolve().parents[1] / 'scripts/profile_manifest_runs.py'
spec = importlib.util.spec_from_file_location('manifest_runs_test', path)
runs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runs)


class ManifestRunsTests(unittest.TestCase):
    def test_default_gaps_are_counted_and_affine_neighbors_merge(self):
        manifest = {'sources': [{}, {}], 'overlays': [
            {'gpa': 4096, 'length': 4096, 'source': 1, 'source_offset': 12288},
            {'gpa': 8192, 'length': 4096, 'source': 1, 'source_offset': 16384}],
            'regions': [{'gpa': 0, 'length': 16384, 'default': {'source': 0, 'source_offset': 0}}]}
        row = runs.profile(manifest)
        self.assertEqual(row['overlay_count'], 2)
        self.assertEqual(row['runs_before_coalescing'], 4)
        self.assertEqual(row['native_run_count'], 3)

    def test_mmio_hole_clips_global_overlay_and_preserves_source_offset(self):
        manifest = {'sources': [{}], 'overlays': [
            {'gpa': 0, 'length': 32768, 'source': 0, 'source_offset': 65536}]}
        before, after = runs.runs_for_region(manifest,
            {'gpa': 16384, 'length': 8192, 'default': {'source': 0, 'source_offset': 4096}})
        self.assertEqual(after, [(0, 8192, 0, 81920)])

    def test_self_manifest_is_one_run_per_region(self):
        manifest = {'sources': [{}], 'overlays': [], 'regions': [
            {'gpa': 0, 'length': 16384, 'default': {'source': 0, 'source_offset': 0}}]}
        self.assertEqual(runs.profile(manifest)['native_run_count'], 1)
