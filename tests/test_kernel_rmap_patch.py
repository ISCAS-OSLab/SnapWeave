"""Packaging/contract guards, not a replacement for booted-kernel MM tests."""
import hashlib
import json
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]


class KernelRmapPatchTests(unittest.TestCase):
    def test_patch_and_source_ledger_agree(self):
        lock = json.loads((ROOT / 'provenance/lineage-patch-lock.json').read_text())
        patch = (ROOT / 'patches/lineage-patch.patch').read_text()
        files = re.findall(r'^diff --git a/(\S+) b/', patch, re.M)
        self.assertEqual(set(files), set(lock['files']))
        self.assertTrue(lock['experimental'])
        for name in ('include/linux/lineage_rmap.h', 'mm/lineage_rmap.c'):
            self.assertEqual(hashlib.sha256((ROOT / 'code/kernel-rmap' / name).read_bytes()).hexdigest(),
                lock['files'][name]['artifact_sha256'])

    def test_all_primary_hooks_are_present(self):
        patch = (ROOT / 'patches/lineage-patch.patch').read_text()
        for marker in ('i_lineage_mmap', 'lineage_rmap_walk(mapping,',
            'file_rmap_unlink(vma)', 'file_rmap_offset', 'lineage_end',
            'file_rmap_mappings(vma, vm_lock_mapping)',
            'file_rmap_mappings(vma, lineage_unlock_mapping)',
            'MADV_DOFORK', 'CONFIG_LINEAGE_FILE_RMAP'):
            self.assertIn(marker, patch)

    def test_driver_keeps_legacy_and_fixed_modes_separate(self):
        driver = (ROOT / 'code/snapweave/snapweave.c').read_text()
        self.assertIn('if (enable_file_rmap && !file_rmap_available)', driver)
        self.assertIn('vma->vm_ops = &lineage_vm_ops;', driver)
        self.assertIn('vma->vm_ops = &lineage_file_rmap_vm_ops;', driver)
        self.assertIn('.may_split = lineage_fixed_may_split', driver)
        self.assertIn('.mprotect = lineage_fixed_mprotect', driver)

    def test_registration_prepares_before_publication_and_releases_write_guards(self):
        # Contract/packaging check only; the booted-kernel guard tests exercise semantics.
        source = (ROOT / 'code/kernel-rmap/mm/lineage_rmap.c').read_text()
        self.assertLess(source.index('deny_write_access(run->file)'),
                        source.index('lineage_publish_entries(layout->entries, count);'))
        self.assertIn('run->address != next', source)
        self.assertIn('if (next != vma->vm_end)', source)
        self.assertIn('lineage_free_layout(layout, false);', source)
        self.assertIn('allow_write_access(entry->file)', source)
        self.assertIn('return ERR_PTR(error)', source)

    def test_ioctl_user_copies_are_outside_mmap_shared_context_lock(self):
        # Packaging guard: real lock ordering must also pass booted lockdep.
        source = (ROOT / 'code/snapweave/snapweave.c').read_text()
        ioctl = source[source.index('static long lineage_ioctl('):source.index('static const struct file_operations')]
        inner = ioctl[ioctl.index('mutex_lock(&ctx->lock);'):ioctl.index('out:\n')]
        self.assertNotIn('copy_from_user(', inner)
        self.assertNotIn('copy_to_user(', inner)
        self.assertIn('mutex_lock(&ctx->ioctl_lock);', ioctl)
        mmap = source[source.index('static int lineage_mmap('):].split('\n}', 1)[0]
        self.assertNotIn('ioctl_lock', mmap)
