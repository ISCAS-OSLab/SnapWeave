"""Syntax-check documented Bash commands without executing upgrade/builds."""
from pathlib import Path
import re
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]


GUIDES = (
    "README.md", "INSTALL.md", "builder/README.md",
    "docs/quick-run.md", "docs/full-run.md", "examples/freecad/README.md",
)


class DocumentedShellTests(unittest.TestCase):
    def test_local_links(self):
        for guide in GUIDES:
            path = ROOT / guide
            for link in re.findall(r"\]\(([^)]+)\)", path.read_text()):
                target = link.partition("#")[0]
                if target and "://" not in target:
                    with self.subTest(guide=guide, link=link):
                        self.assertTrue((path.parent / target).exists(), link)

    def test_release_guide_commands(self):
        for guide in GUIDES:
            blocks = re.findall(r"^```(sh|bash)\n(.*?)^```", (ROOT / guide).read_text(), re.M | re.S)
            self.assertTrue(blocks, guide)
            for index, (shell, block) in enumerate(blocks, 1):
                with self.subTest(guide=guide, block=index):
                    result = subprocess.run([shell, "-n"], input=block, capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0, result.stderr)

    def test_config_shell_syntax(self):
        for path in (ROOT/"config").glob("*.example.sh"):
            result = subprocess.run(["bash", "-n", str(path)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, f"{path}: {result.stderr}")


if __name__ == "__main__": unittest.main()
