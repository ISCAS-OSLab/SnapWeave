"""Check runner interfaces without starting a VM or changing the host."""
import os
from pathlib import Path
import subprocess
import shutil
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class RunnerTests(unittest.TestCase):
    def test_syntax(self):
        for path in (ROOT / "scripts").rglob("*.sh"):
            subprocess.run(["bash", "-n", path], check=True)
        subprocess.run(["sh", "-n", ROOT / "scripts/qemu/init"], check=True)

    def test_arguments(self):
        for name, args, expected in [
            ("quick_run", ["--help"], 0), ("quick_run", ["--nested", "--tcg"], 2),
            ("full_run", ["--help"], 0), ("full_run", ["record", "--bad"], 1),
            ("cube_run", ["record", "--fast"], 1), ("cube_run", ["record", "id", "--bad"], 1),
            ("cube_run", [], 0), ("cube_run", ["install"], 1),
            ("cube_run", ["record"], 1), ("cube_run", ["measure", "--typo"], 1),
        ]:
            with self.subTest(name=name, args=args):
                result = subprocess.run(["bash", f"scripts/{name}.sh", *args],
                                        cwd=ROOT, capture_output=True)
                self.assertEqual(result.returncode, expected, result.stderr)

    def test_qemu_record_arguments(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "SnapWeave"
            for subdir in ("scripts/qemu", "config", ".venv/bin", "bin"):
                (root / subdir).mkdir(parents=True, exist_ok=True)
            for script in ("full_run.sh", "cube_run.sh", "qemu/full-record.sh"):
                shutil.copy(ROOT / "scripts" / script, root / "scripts" / script)
            (root / "config/env.local.sh").write_text("export CUBE_API_KEY=test\n")
            ssh = root / "bin/ssh"
            ssh.write_text('#!/bin/bash\ncd "$VM_ROOT" && bash -c "${!#}"\n')
            ssh.chmod(0o755)
            python = root / ".venv/bin/python"
            python.write_text('#!/bin/bash\ncase "$2" in template) echo tpl-new;; record) echo "$@";; esac\n')
            python.chmod(0o755)
            for template, flags in [("", []), ("tpl-ready", ["--fast"])]:
                env = dict(os.environ, PATH=f"{root}/bin:"+os.environ["PATH"],
                           VM_ROOT=directory, TEMPLATE_ID=template, FREECAD_WORK=str(root / "task"))
                result = subprocess.run(["bash", "scripts/full_run.sh", "record", *flags],
                                        cwd=root, env=env, text=True, capture_output=True, check=True)
                self.assertEqual(result.stdout.splitlines()[-1].split(),
                                 ["examples/freecad/run.py", "record", template or "tpl-new",
                                  f"{root}/task/assets/task_103", f"{root}/task/recording", *flags])

    def test_nested_guest_build(self):
        subprocess.run(["gcc", "-Wall", "-Wextra", "-Werror", "-DSNAPWEAVE_TEST_KVM",
                        "-Iscripts/qemu", "-fsyntax-only", "code/snapweave/snapweave_test.c"],
                       cwd=ROOT, check=True)

    def test_bad_kernel_package(self):
        with tempfile.TemporaryDirectory() as directory:
            package = Path(directory) / "bad.deb"
            package.write_bytes(b"corrupt")
            result = subprocess.run(["bash", "scripts/kernel_input.sh", directory],
                                    env=dict(os.environ, SNAPWEAVE_KERNEL_DEB=str(package), LC_ALL="C"),
                                    cwd=ROOT, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"FAILED", result.stdout)
