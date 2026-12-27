#!/usr/bin/env python3
"""Prepare a separate bulk-mmap host tree; never modify a booted baseline."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--source', type=Path, default=ROOT/'_work/kernel-preparation/multivma')
    p.add_argument('--destination', type=Path, default=ROOT/'_work/linux-lineage-patch')
    p.add_argument('--refresh', action='store_true',
                   help='refresh owned generated files only after checking their previous hashes')
    args = p.parse_args()
    source, dest = args.source.resolve(), args.destination.resolve()
    if source == dest or source in dest.parents or dest in source.parents:
        p.error('source and destination must be separate non-nested trees')
    record = json.loads((source/'LINEAGE-MULTIVMA-RA-PROVENANCE.json').read_text())
    for name, digest in record['files'].items():
        if sha(source/name) != digest:
            p.error('multi-VMA baseline changed: '+name)
    assets = {
        'include/linux/lineage_rmap.h': ROOT/'code/kernel-rmap/include/linux/lineage_rmap.h',
        'mm/lineage_rmap.c': ROOT/'code/kernel-rmap/mm/lineage_rmap.c',
        'mm/lineage_batch_mmap.c': ROOT/'code/host-multivma-ra/lineage_batch_mmap.c',
        'include/uapi/linux/lineage_batch_mmap.h': ROOT/'code/host-multivma-ra/lineage_batch_mmap.h',
    }
    inputs = dict(source=str(source), baseline_marker_sha256=sha(source/'LINEAGE-MULTIVMA-RA-PROVENANCE.json'),
                  baseline_makefile_sha256=sha(source/'mm/Makefile'),
                  assets={name:sha(asset) for name,asset in assets.items()})
    marker = dest/'LINEAGE-HOST-PROVENANCE.json'
    if dest.exists():
        previous = json.loads(marker.read_text())
        if previous['inputs'] != inputs and not args.refresh:
            p.error('batch inputs changed; use a fresh --destination, never overwrite a prepared tree')
        for name,digest in previous['files'].items():
            if sha(dest/name) != digest:
                p.error('prepared file changed: '+name)
    else:
        dest.mkdir(parents=True)
        subprocess.run(['cp','-a','--reflink=auto',str(source)+'/.',str(dest)],check=True)
    if not marker.exists() or args.refresh:
        for name,asset in assets.items():
            if marker.exists() and name not in previous['files'] and (dest/name).exists():
                if not (source/name).exists() or sha(dest/name) != sha(source/name):
                    p.error('inherited file changed: '+name)
            if not (dest/name).exists() or sha(dest/name) != sha(asset):
                (dest/name).write_bytes(asset.read_bytes())
        makefile = dest/'mm/Makefile'
        content = ((source/'mm/Makefile').read_text()+
            '\n# Experimental native 64-bit bulk ordinary-file mmap device.\n'
            'obj-$(CONFIG_X86_64) += lineage_batch_mmap.o\n')
        if makefile.read_text() != content:
            makefile.write_text(content)
        files = list(assets)+['mm/Makefile']
        marker.write_text(json.dumps(dict(inputs=inputs,files={name:sha(dest/name) for name in files}),indent=2)+'\n')
    print('Prepared lineage-patch kernel:',dest)
    print('No kernel installed, service restarted or module loaded.')


if __name__ == '__main__':
    main()
