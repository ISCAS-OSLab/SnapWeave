"""Verify the pinned Cube revision, SDK, and snapshot metadata path."""
import hashlib
import json
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]


class ReleaseLockTests(unittest.TestCase):
    def setUp(self):
        self.lock = json.loads((ROOT/"provenance/source-lock.json").read_text())

    def test_db_compatible_v07_baseline(self):
        self.assertIsNone(self.lock.get("base_tag"))
        self.assertEqual(self.lock["base_commit"], "a706c83e53b2dbe03b78985421d1612fbdb183e9")

    def test_pristine_matching_sdk(self):
        self.assertEqual(self.lock["sdk_base_commit"], self.lock["base_commit"])
        self.assertEqual(len(self.lock["sdk_files"]), 25)
        for name, checksum in self.lock["sdk_files"].items():
            self.assertEqual(hashlib.sha256((ROOT/name).read_bytes()).hexdigest(), checksum, name)

    def test_patch_matches_selected_file_set(self):
        patch = (ROOT/"patches/snapweave-cube.patch").read_text()
        files = re.findall(r"^diff --git a/(\S+) b/", patch, re.M)
        self.assertCountEqual(files, self.lock["selected_cube_files"].keys())

    def test_control_plane_bridge_cannot_be_omitted(self):
        required = {
            "CubeAPI/src/services/sandboxes.rs",
            "CubeMaster/pkg/base/constants/constants.go",
            "CubeMaster/pkg/service/sandbox/util.go",
            "CubeMaster/pkg/service/sandbox/util_test.go",
            "CubeMaster/pkg/service/httpservice/cube/cubeboxutil.go",
            "CubeMaster/pkg/service/httpservice/cube/cubeboxutil_test.go",
            "CubeMaster/pkg/templatecenter/store.go",
            "CubeMaster/pkg/templatecenter/store_test.go",
        }
        self.assertTrue(required.issubset(self.lock["selected_cube_files"]))
        api = (ROOT/"code/cube-overlay/CubeAPI/src/services/sandboxes.rs").read_text()
        master = (ROOT/"code/cube-overlay/CubeMaster/pkg/service/sandbox/util.go").read_text()
        self.assertIn("promote_lineage_metadata(&mut meta, &mut annotations);", api)
        self.assertIn("if k == constants.CubeAnnotationSnapshotLineageManifestURL ||", master)

    def test_lineage_manifest_is_not_inherited(self):
        for name in ("CubeMaster/pkg/service/httpservice/cube/cubeboxutil.go", "CubeMaster/pkg/templatecenter/store.go"):
            source = (ROOT/"code/cube-overlay"/name).read_text()
            self.assertIn("if k == constants.CubeAnnotationSnapshotLineageManifestURL {", source)
        cubelet = (ROOT/"code/cube-overlay/Cubelet/services/cubebox/cube_container_create.go").read_text()
        self.assertIn("delete(cntrReq.Annotations, constants.AnnotationVMSnapshotLineageManifestURL)", cubelet)


if __name__ == "__main__": unittest.main()
