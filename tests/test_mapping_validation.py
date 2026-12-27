import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]


class KernelControlTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("cc") and sys.platform == "linux", "Linux C compiler required")
    def test_fragmented_ordinary_routing_and_ineffective_reclaim_fail_closed(self):
        with tempfile.TemporaryDirectory(prefix="lineage-fragments-") as directory:
            binary = Path(directory) / "worker"
            subprocess.run(["cc", "-O2", "-pthread", "-Wall", "-Wextra", "-Werror", "-o", str(binary),
                str(ROOT / "code/snapweave/validate_mapping.c")], check=True)
            # /dev/null cannot reclaim. Routing/CoW/discard still run, and the
            # reclaim criterion MUST fail without any root/cgroup side effects.
            process = subprocess.run([str(binary), "ordinary", directory, "/dev/null", "8"],
                env=dict(os.environ, LINEAGE_TEST_LAYOUT="fragmented", LINEAGE_TEST_FRAGMENT_RUNS="2048",
                         LINEAGE_TEST_RECLAIM_ROUNDS="1"), capture_output=True, text=True, timeout=20)
            self.assertEqual(process.returncode, 1, process.stderr + process.stdout)
            rows = [json.loads(line) for line in process.stdout.splitlines()]
            by_name = {row['test']: row for row in rows}
            self.assertTrue(by_name['fragmented_mapping_shape']['pass'])
            self.assertTrue(by_name['fragmented_final_refault_content']['pass'])
            row = by_name['fragmented_reclaim_round']
            self.assertEqual(row['vmas'], 2048)
            self.assertEqual(row['present_before'], 2048)
            self.assertEqual(row['present_after'], 2048)
            self.assertFalse(row['pass'])

    @unittest.skipUnless(shutil.which("cc") and sys.platform == "linux", "Linux C compiler required")
    def test_ordinary_mapping_oracle(self):
        with tempfile.TemporaryDirectory(prefix="lineage-control-") as directory:
            binary = Path(directory) / "worker"
            subprocess.run(["cc", "-O2", "-pthread", "-Wall", "-Wextra", "-Werror", "-o", str(binary),
                str(ROOT / "code/snapweave/validate_mapping.c")], check=True)
            process = subprocess.run([str(binary), "ordinary", directory], capture_output=True, text=True, timeout=15)
            self.assertEqual(process.returncode, 0, process.stderr + process.stdout)
            records = [json.loads(line) for line in process.stdout.splitlines()]
            names = {record["test"] for record in records if record.get("pass")}
            self.assertIn("mixed_sources_nonidentity_offsets", names)
            self.assertIn("split_before_first_fault", names)
            self.assertIn("split_then_discard_refault", names)
            self.assertIn("write_first_fault_is_private", names)
            self.assertIn("split_inside_overlay_before_fault", names)
            self.assertIn("split_inside_overlay_discard_refault", names)
            self.assertIn("unmap_head_refault", names)
            self.assertIn("same_file_nonidentity_alias_contents", names)
            self.assertIn("same_file_alias_cow_isolation", names)
            self.assertIn("same_file_alias_discard_refault", names)


class ResidentStateTests(unittest.TestCase):
    def test_state_lives_across_independent_client_connections(self):
        with tempfile.TemporaryDirectory(prefix="resident-fixture-") as directory:
            path = Path(directory) / "control.sock"
            process = subprocess.Popen([sys.executable, str(ROOT / "tests/fixtures/resident_state_server.py"), str(path), "16"],
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            try:
                deadline = time.monotonic() + 5
                while not path.exists():
                    if process.poll() is not None: self.fail(process.stderr.read().decode())
                    if time.monotonic() > deadline: self.fail("fixture failed to listen")
                    time.sleep(0.02)
                def request(payload):
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                        connection.settimeout(3)
                        connection.connect(str(path))
                        connection.sendall((json.dumps(payload) + "\n").encode())
                        with connection.makefile("r") as stream: return json.loads(stream.readline())
                expected = bytearray(b"".join(bytes([i]) * 4096 for i in range(16)))
                self.assertEqual(request({"action": "status"})["sha256"], hashlib.sha256(expected).hexdigest())
                request({"action": "write", "page": 5, "value": 253})
                expected[5 * 4096:6 * 4096] = bytes([253]) * 4096
                observed = request({"action": "status"})
                self.assertEqual(observed, {"sha256": hashlib.sha256(expected).hexdigest(), "version": 1, "bytes": len(expected)})
                self.assertEqual([item.name for item in Path(directory).iterdir()], ["control.sock"])
            finally:
                process.terminate()
                process.wait(timeout=5)
                process.stderr.close()


if __name__ == "__main__": unittest.main()
