"""Regression checks for the high-core-count CubeProxy startup failure."""
import importlib.util
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('proxy_limits', ROOT / 'scripts/configure_proxy_limits.py')
proxy_limits = importlib.util.module_from_spec(spec)
spec.loader.exec_module(proxy_limits)

COMPOSE = ('services:\n  cube-proxy:\n    image: proxy:test\n'
           '    network_mode: host\n    restart: unless-stopped\n')


class ProxyLimitsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        for name in proxy_limits.FILES:
            (self.directory / name).write_text(COMPOSE)

    def test_dry_run_then_repeat_updates_both_runtime_and_template(self):
        self.assertEqual(len(proxy_limits.configure(self.directory)), 2)
        for name in proxy_limits.FILES:
            self.assertEqual((self.directory / name).read_text(), COMPOSE)
        self.assertEqual(len(proxy_limits.configure(self.directory, execute=True)), 2)
        first = [(self.directory / name).read_bytes() for name in proxy_limits.FILES]
        for content in first:
            self.assertIn(b'soft: 262144\n        hard: 262144', content)
            self.assertIn(b'restart: unless-stopped', content)
        self.assertEqual(proxy_limits.configure(self.directory, execute=True), [])
        self.assertEqual(first, [(self.directory / name).read_bytes() for name in proxy_limits.FILES])

    def test_custom_second_file_does_not_partially_change_first(self):
        second = self.directory / proxy_limits.FILES[1]
        custom = COMPOSE + '    ulimits:\n      nofile: 4096\n'
        second.write_text(custom)
        with self.assertRaisesRegex(ValueError, 'custom ulimits'):
            proxy_limits.configure(self.directory, execute=True)
        self.assertEqual((self.directory / proxy_limits.FILES[0]).read_text(), COMPOSE)
        self.assertEqual(second.read_text(), custom)

    def test_unrecognized_second_layout_does_not_partially_change_first(self):
        second = self.directory / proxy_limits.FILES[1]
        second.write_text('services: {}\n')
        with self.assertRaisesRegex(ValueError, 'Unexpected compose layout'):
            proxy_limits.configure(self.directory, execute=True)
        self.assertEqual((self.directory / proxy_limits.FILES[0]).read_text(), COMPOSE)
        self.assertEqual(second.read_text(), 'services: {}\n')


if __name__ == '__main__':
    unittest.main()
