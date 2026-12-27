import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/register_local_components.py'
spec = importlib.util.spec_from_file_location('register_components', SCRIPT)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class ComponentRegistrationTests(unittest.TestCase):
    def test_selected_shim_does_not_require_or_modify_other_components(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            live, inventory = root / 'live', root / 'inventory'
            (live / 'cube-shim').mkdir(parents=True)
            (live / 'cube-shim' / 'payload').write_bytes(b'new-shim')
            with patch.object(module, 'TOOLBOX', live), patch.object(module, 'INVENTORY', inventory), \
                    patch.object(module.os, 'geteuid', return_value=0), \
                    patch('sys.argv', ['register', '--execute', '--component', 'cube-shim']):
                module.main()
            self.assertTrue((live / 'cube-shim' / 'version.json').exists())
            self.assertEqual([item.name for item in inventory.iterdir()], ['cube-shim'])
            self.assertFalse((live / 'cube-image').exists())

    def test_distinct_inventory_preserves_old_files_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            live, inventory = root / 'live', root / 'inventory'
            for name in module.COMPONENTS:
                (live / name).mkdir(parents=True)
                (live / name / 'payload').write_bytes(b'new-' + name.encode())
                old = inventory / name / 'v0.7.0'
                old.mkdir(parents=True)
                (old / 'payload').write_bytes(b'old')
            with patch.object(module, 'TOOLBOX', live), patch.object(module, 'INVENTORY', inventory), \
                    patch.object(module.os, 'geteuid', return_value=0), \
                    patch('sys.argv', ['register', '--execute']):
                module.main()
                # Avoid a same-second backup-name collision on this second call.
                with patch.object(module.time, 'strftime', return_value='next-run'):
                    module.main()
            for name, keys in module.COMPONENTS.items():
                metadata = json.loads((live / name / 'version.json').read_text())
                version = metadata['components'][keys[0]]['version']
                self.assertTrue(version.startswith('research-'))
                self.assertEqual((inventory / name / version / 'payload').read_bytes(),
                                 (live / name / 'payload').read_bytes())
                self.assertEqual((inventory / name / 'v0.7.0' / 'payload').read_bytes(), b'old')
                self.assertEqual(len(list((inventory / name).glob('research-*'))), 1)


if __name__ == '__main__':
    unittest.main()
