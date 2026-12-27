#!/usr/bin/env python3
"""Prepare a verified host source tree, or explicitly export the maintained patch."""
import argparse
import difflib
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def replace_once(text, old, new):
    if text.count(old) != 1:
        raise ValueError('Kernel source anchor is not unique: ' + old[:100])
    return text.replace(old, new, 1)


def changes(source):
    def read(name):
        return (source / name).read_text()
    result = {}
    result['include/linux/fs.h'] = replace_once(read('include/linux/fs.h'),
        '\tstruct rb_root_cached\ti_mmap;\n',
        '\tstruct rb_root_cached\ti_mmap;\n#ifdef CONFIG_LINEAGE_FILE_RMAP\n'
        '\t/* Mixed-file VMA run records, protected by i_mmap_rwsem. */\n'
        '\tstruct rb_root_cached\ti_lineage_mmap;\n#endif\n')
    result['include/linux/fs.h'] = replace_once(result['include/linux/fs.h'],
        '\treturn\t!RB_EMPTY_ROOT(&mapping->i_mmap.rb_root);',
        '#ifdef CONFIG_LINEAGE_FILE_RMAP\n'
        '\tif (!RB_EMPTY_ROOT(&mapping->i_lineage_mmap.rb_root))\n\t\treturn 1;\n#endif\n'
        '\treturn\t!RB_EMPTY_ROOT(&mapping->i_mmap.rb_root);')
    result['fs/inode.c'] = replace_once(read('fs/inode.c'),
        '\tmapping->i_mmap = RB_ROOT_CACHED;\n',
        '\tmapping->i_mmap = RB_ROOT_CACHED;\n#ifdef CONFIG_LINEAGE_FILE_RMAP\n'
        '\tmapping->i_lineage_mmap = RB_ROOT_CACHED;\n#endif\n')
    result['include/linux/mm.h'] = replace_once(read('include/linux/mm.h'),
        '\tvoid (*close)(struct vm_area_struct * area);\n',
        '\tvoid (*close)(struct vm_area_struct * area);\n#ifdef CONFIG_LINEAGE_FILE_RMAP\n'
        '\t/* Experimental fixed-VMA file rmap. Unlink before page-table free. */\n'
        '\tvoid (*file_rmap_unlink)(struct vm_area_struct *vma);\n'
        '\tpgoff_t (*file_rmap_offset)(struct vm_area_struct *vma,\n'
        '\t\tunsigned long address, unsigned long *run_end);\n'
        '\tvoid (*file_rmap_mappings)(struct vm_area_struct *vma,\n'
        '\t\tvoid (*visit)(struct mm_struct *, struct address_space *));\n#endif\n')
    result['include/linux/rmap.h'] = replace_once(read('include/linux/rmap.h'),
        '\tunsigned int flags;\n};\n\n#define DEFINE_FOLIO_VMA_WALK',
        '\tunsigned int flags;\n#ifdef CONFIG_LINEAGE_FILE_RMAP\n'
        '\tunsigned long lineage_end; /* fixed limit for one alias run */\n#endif\n'
        '};\n\n#define DEFINE_FOLIO_VMA_WALK')
    text = read('mm/internal.h')
    anchor = '\t/* Common case, plus ->pgoff is invalid for KSM */\n'
    text = replace_once(text, anchor, '''#ifdef CONFIG_LINEAGE_FILE_RMAP
	if (vma->vm_ops && vma->vm_ops->file_rmap_offset &&
	    !folio_test_anon(pfn_folio(pvmw->pfn))) {
		unsigned long run_end, pages;
		pgoff_t source;

		if (pvmw->lineage_end)
			return pvmw->lineage_end;
		source = vma->vm_ops->file_rmap_offset(vma, pvmw->address, &run_end);
		if (WARN_ON_ONCE(source < pvmw->pgoff ||
				source - pvmw->pgoff >= pvmw->nr_pages ||
				run_end <= pvmw->address || run_end > vma->vm_end))
			return pvmw->address;
		pages = min(pvmw->nr_pages - (source - pvmw->pgoff),
			    (run_end - pvmw->address) >> PAGE_SHIFT);
		pvmw->lineage_end = pvmw->address + (pages << PAGE_SHIFT);
		return pvmw->lineage_end;
	}
#endif
''' + anchor)
    result['mm/internal.h'] = text
    text = read('mm/rmap.c')
    text = replace_once(text, '#include <linux/rmap.h>\n',
        '#include <linux/rmap.h>\n#ifdef CONFIG_LINEAGE_FILE_RMAP\n#include <linux/lineage_rmap.h>\n#endif\n')
    # Touch only the actual file-walk implementation, not the forward declaration.
    start = text.index('static void __rmap_walk_file(struct folio *folio, struct address_space *mapping,',
        text.index('/**\n * __rmap_walk_file()'))
    end = text.index('\n/*\n * rmap_walk_file -', start)
    part = text[start:end]
    part = replace_once(part, '\t}\ndone:\n', '\t}\n#ifdef CONFIG_LINEAGE_FILE_RMAP\n'
        '\tlineage_rmap_walk(mapping, pgoff_start, pgoff_end, folio, rwc);\n#endif\ndone:\n')
    result['mm/rmap.c'] = text[:start] + part + text[end:]
    text = read('mm/migrate.c')
    old = '\t\tif (folio_test_large(folio) && !folio_test_hugetlb(folio))\n\t\t\tidx = linear_page_index(vma, pvmw.address) - pvmw.pgoff;'
    text = replace_once(text, old, '''		if (folio_test_large(folio) && !folio_test_hugetlb(folio)) {
#ifdef CONFIG_LINEAGE_FILE_RMAP
			if (!folio_test_anon(folio) && vma->vm_ops &&
			    vma->vm_ops->file_rmap_offset) {
				unsigned long run_end;

				idx = vma->vm_ops->file_rmap_offset(vma,
					pvmw.address, &run_end) - pvmw.pgoff;
			} else
#endif
				idx = linear_page_index(vma, pvmw.address) - pvmw.pgoff;
		}
'''.rstrip())
    result['mm/migrate.c'] = text
    result['mm/vma.c'] = replace_once(read('mm/vma.c'),
        '\tif (vma->vm_file == NULL)\n\t\treturn;\n',
        '#ifdef CONFIG_LINEAGE_FILE_RMAP\n'
        '\tif (vma->vm_ops && vma->vm_ops->file_rmap_unlink)\n'
        '\t\tvma->vm_ops->file_rmap_unlink(vma);\n#endif\n'
        '\tif (vma->vm_file == NULL)\n\t\treturn;\n')
    result['mm/vma.c'] = replace_once(result['mm/vma.c'],
        '\t\t\tvm_lock_mapping(mm, vma->vm_file->f_mapping);\n\t}\n\n\tvma_iter_init(&vmi, mm, 0);\n\tfor_each_vma(vmi, vma) {\n\t\tif (signal_pending(current))\n\t\t\tgoto out_unlock;\n\t\tif (vma->anon_vma)',
        '\t\t\tvm_lock_mapping(mm, vma->vm_file->f_mapping);\n'
        '#ifdef CONFIG_LINEAGE_FILE_RMAP\n'
        '\t\tif (vma->vm_ops && vma->vm_ops->file_rmap_mappings)\n'
        '\t\t\tvma->vm_ops->file_rmap_mappings(vma, vm_lock_mapping);\n#endif\n'
        '\t}\n\n\tvma_iter_init(&vmi, mm, 0);\n\tfor_each_vma(vmi, vma) {\n\t\tif (signal_pending(current))\n\t\t\tgoto out_unlock;\n\t\tif (vma->anon_vma)')
    result['mm/vma.c'] = replace_once(result['mm/vma.c'],
        'void mm_drop_all_locks(struct mm_struct *mm)\n',
        '#ifdef CONFIG_LINEAGE_FILE_RMAP\n'
        'static void lineage_unlock_mapping(struct mm_struct *mm, struct address_space *mapping)\n'
        '{\n\tvm_unlock_mapping(mapping);\n}\n#endif\n\n'
        'void mm_drop_all_locks(struct mm_struct *mm)\n')
    result['mm/vma.c'] = replace_once(result['mm/vma.c'],
        '\t\t\tvm_unlock_mapping(vma->vm_file->f_mapping);\n',
        '\t\t\tvm_unlock_mapping(vma->vm_file->f_mapping);\n'
        '#ifdef CONFIG_LINEAGE_FILE_RMAP\n'
        '\t\tif (vma->vm_ops && vma->vm_ops->file_rmap_mappings)\n'
        '\t\t\tvma->vm_ops->file_rmap_mappings(vma, lineage_unlock_mapping);\n#endif\n')
    result['mm/mremap.c'] = replace_once(read('mm/mremap.c'),
        '\tif (!vma)\n\t\treturn -EFAULT;\n\n\t/* If mseal()',
        '\tif (!vma)\n\t\treturn -EFAULT;\n#ifdef CONFIG_LINEAGE_FILE_RMAP\n'
        '\t/* Initial API permits fixed-address, unsplittable mappings only. */\n'
        '\tif (vma->vm_ops && vma->vm_ops->file_rmap_unlink)\n'
        '\t\treturn -EOPNOTSUPP;\n#endif\n\n\t/* If mseal()')
    result['mm/madvise.c'] = replace_once(read('mm/madvise.c'),
        '\tif (new_flags == vma->vm_flags && (!set_new_anon_name ||\n',
        '#ifdef CONFIG_LINEAGE_FILE_RMAP\n'
        '\t/* In particular, do not allow MADV_DOFORK to bypass DONTCOPY. */\n'
        '\tif (vma->vm_ops && vma->vm_ops->file_rmap_unlink)\n'
        '\t\treturn -EOPNOTSUPP;\n#endif\n'
        '\tif (new_flags == vma->vm_flags && (!set_new_anon_name ||\n')
    result['mm/Kconfig'] = replace_once(read('mm/Kconfig'),
        'menu "Memory Management options"\n', '''menu "Memory Management options"

config LINEAGE_FILE_RMAP
	bool "Experimental fixed-address mixed-file VMA reverse mapping"
	depends on MMU
	default n
	help
	  Research-only support for immutable-file run reverse mappings attached
	  to a single real VMA. Registered VMAs must reject splitting, moving and
	  protection changes. File truncate/hwpoison traversal is not integrated.
	  This is not a production-ready general-purpose mmap facility.
''')
    result['mm/Makefile'] = read('mm/Makefile') + '\nobj-$(CONFIG_LINEAGE_FILE_RMAP) += lineage_rmap.o\n'
    for name in ('include/linux/lineage_rmap.h', 'mm/lineage_rmap.c'):
        result[name] = (ROOT / 'code/kernel-rmap' / name).read_text()
    return result


PATCH = ROOT / 'patches/lineage-patch.patch'
LOCK = ROOT / 'provenance/lineage-patch-lock.json'


def export_patch(source, ledger):
    updated = changes(source)
    patch, files = [], {}
    for name, after in sorted(updated.items()):
        original = source / name
        before = original.read_text() if original.exists() else ''
        files[name] = {'base_sha256': hashlib.sha256(before.encode()).hexdigest(),
            'artifact_sha256': hashlib.sha256(after.encode()).hexdigest()}
        patch.append('diff --git a/' + name + ' b/' + name + '\n')
        if not original.exists():
            patch.append('new file mode 100644\n')
        patch.extend(difflib.unified_diff(before.splitlines(True), after.splitlines(True),
            fromfile='a/' + name if original.exists() else '/dev/null', tofile='b/' + name))
    data = ''.join(patch).encode()
    ledger.update(files=files, patch_sha256=hashlib.sha256(data).hexdigest())
    PATCH.write_bytes(data)
    LOCK.write_text(json.dumps(ledger, indent=2) + '\n')


def verify_files(tree, hashes, allow_missing=False):
    for name, expected in hashes.items():
        path = tree / name
        data = b'' if allow_missing and not path.exists() else path.read_bytes()
        if hashlib.sha256(data).hexdigest() != expected:
            raise SystemExit(f'Checksum mismatch: {path}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--destination', type=Path)
    action.add_argument('--export-patch', action='store_true', help='maintainer: rewrite the distributed patch and checksum ledger')
    args = parser.parse_args()
    source = args.source.resolve()
    if 'VERSION = 7\nPATCHLEVEL = 0\nSUBLEVEL = 14\n' not in (source / 'Makefile').read_text():
        parser.error('Expected the pinned Linux 7.0.14 source')
    ledger = json.loads(LOCK.read_text())
    verify_files(source, {k: v['base_sha256'] for k, v in ledger['files'].items()}, allow_missing=True)
    if args.export_patch:
        export_patch(source, ledger)
        return
    if hashlib.sha256(PATCH.read_bytes()).hexdigest() != ledger['patch_sha256']:
        parser.error('Distributed patch differs from the lock file')
    dest = args.destination.resolve()
    if source == dest or source in dest.parents or dest in source.parents:
        parser.error('Source and destination must be separate non-nested directories')
    expected = {k: v['artifact_sha256'] for k, v in ledger['files'].items()}
    marker = 'LINEAGE-RMAP-PROVENANCE.json'
    if dest.exists():
        if json.loads((dest / marker).read_text())['generated_files'] != expected:
            parser.error('Existing destination uses different inputs')
        verify_files(dest, expected)
    else:
        dest.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
            tree = Path(temp) / 'source'
            subprocess.run(['cp', '-a', '--reflink=auto', source, tree], check=True)
            subprocess.run(['patch', '--batch', '--forward', '--fuzz=0', '-p1', '-i', PATCH], cwd=tree, check=True)
            verify_files(tree, expected)
            (tree / marker).write_text(json.dumps({'generated_files': expected}, indent=2) + '\n')
            tree.rename(dest)
    print('Prepared host kernel:', dest)


if __name__ == '__main__':
    main()
