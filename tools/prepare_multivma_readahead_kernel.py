#!/usr/bin/env python3
"""Prepare an experimental kernel tree; never alter the native-RA baseline."""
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
    p.add_argument('--source',type=Path,default=ROOT/'_work/kernel-preparation/readahead')
    p.add_argument('--destination',type=Path,default=ROOT/'_work/kernel-preparation/multivma')
    args = p.parse_args()
    source,dest = args.source.resolve(),args.destination.resolve()
    if source == dest or source in dest.parents or dest in source.parents:
        p.error('source and destination must be separate, non-nested trees')
    ledger = json.loads((ROOT/'patches/host-kernel-native-readahead.json').read_text())
    for name,record in ledger.items():
        if sha(source/name) != record['after']:
            raise RuntimeError('native-RA baseline differs from pinned overlay: '+name)
    patch = ROOT/'patches/experimental-multi-vma-bounded-ra.patch'
    asset = ROOT/'code/host-multivma-ra/lineage_vma_ra.h'
    marker = dest/'LINEAGE-MULTIVMA-RA-PROVENANCE.json'
    if dest.exists():
        if not marker.is_file():
            raise RuntimeError('destination already exists without provenance; refusing overwrite')
        record = json.loads(marker.read_text())
        if (record['patch_sha256'] != sha(patch) or record['asset_sha256'] != sha(asset) or
            record['baseline_filemap_sha256'] != sha(source/'mm/filemap.c')):
            raise RuntimeError('experiment inputs changed; use a new destination')
        for name,digest in record['files'].items():
            if sha(dest/name) != digest:
                raise RuntimeError('prepared experiment file changed: '+name)
    else:
        cmd = ['patch','--fuzz=0','--batch','--forward','-p1','-i',str(patch)]
        subprocess.run(cmd+['--dry-run'],cwd=source,check=True)
        dest.mkdir(parents=True)
        subprocess.run(['cp','-a','--reflink=auto',str(source)+'/.',str(dest)],check=True)
        subprocess.run(cmd,cwd=dest,check=True)
        (dest/'include/linux/lineage_vma_ra.h').write_bytes(asset.read_bytes())
        files = ('mm/filemap.c','include/linux/lineage_vma_ra.h')
        marker.write_text(json.dumps(dict(baseline=str(source),patch_sha256=sha(patch),
            asset_sha256=sha(asset),baseline_filemap_sha256=sha(source/'mm/filemap.c'),
            files={name:sha(dest/name) for name in files}),indent=2)+'\n')
    print('PASS: experimental multi-VMA readahead tree:',dest)
    print('Native-RA baseline untouched. No kernel installed or booted.')


if __name__ == '__main__':
    main()
