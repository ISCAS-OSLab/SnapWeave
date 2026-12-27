"""Build contract guards; these do not compile or boot a kernel."""
from pathlib import Path
import hashlib
import json
import re
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]


class HostKernelBuildTests(unittest.TestCase):
    def test_validated_config_is_pinned_and_is_fresh_build_default(self):
        ledger = json.loads((ROOT / 'provenance/lineage-patch-build.json').read_text())
        config = ROOT / ledger['config']
        self.assertEqual(hashlib.sha256(config.read_bytes()).hexdigest(), ledger['config_sha256'])
        for setting in ('CONFIG_LINEAGE_FILE_RMAP=y', 'CONFIG_DEBUG_INFO_BTF=y',
                        'CONFIG_DEBUG_INFO_BTF_MODULES=y', '# CONFIG_PROVE_LOCKING is not set', 'CONFIG_PSI=y'):
            self.assertIn(setting + '\n', config.read_text())
        script = (ROOT / 'scripts/build_lineage_patch.sh').read_text()
        self.assertIn(ledger['config'], script)
        self.assertIn('CONFIG_LOCALVERSION="' + ledger['kernel_release'].removeprefix('7.0.14') + '"', config.read_text())

    def test_cube_host_btf_is_mandatory(self):
        script = (ROOT / 'scripts/build_lineage_patch.sh').read_text()
        self.assertNotIn('--disable DEBUG_INFO_BTF', script)
        for marker in ('DEBUG_INFO_BTF DEBUG_INFO_BTF_MODULES', 'command -v pahole', '.BTF'):
            self.assertIn(marker, script)

    def test_module_loader_checks_release_and_vermagic(self):
        script = (ROOT / 'scripts/load_snapweave_module.sh').read_text()
        self.assertIn('7.0.14-lineage-patch', script)
        self.assertIn('/sys/kernel/btf/vmlinux', script)
        self.assertIn('modinfo -F vermagic', script)

    def test_kernel_build_scripts_parse(self):
        for script in (ROOT / 'scripts').glob('build_host_*kernel.sh'):
            subprocess.run(['bash', '-n', str(script)], check=True)
