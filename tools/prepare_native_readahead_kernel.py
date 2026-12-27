#!/usr/bin/env python3
"""Reproducible request-bounded native readahead overlay; never install/boot.

The input is the existing, provenance-marked file-rmap Host tree. The output
is a separate source tree; no edits to the baseline source or build directory.
"""
import argparse
import difflib
import hashlib
import json
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]
FILES = ('include/linux/pagemap.h', 'include/linux/lineage_readahead.h',
         'include/linux/lineage_ra_policy.h', 'mm/filemap.c', 'mm/readahead.c')
PATCH = ROOT / 'patches/host-kernel-native-readahead.patch'
LEDGER = ROOT / 'patches/host-kernel-native-readahead.json'


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, default=ROOT / '_work/kernel-preparation/rmap')
    parser.add_argument('--destination', type=Path, default=ROOT / '_work/kernel-preparation/readahead')
    parser.add_argument('--export-patch', action='store_true',
                        help='maintainer: mechanically export reviewed changes from the prepared destination')
    args = parser.parse_args()
    source, dest = args.source.resolve(), args.destination.resolve()
    if source == dest or source in dest.parents or dest in source.parents:
        parser.error('Baseline and output must be separate, non-nested trees')
    if not (source / 'LINEAGE-RMAP-PROVENANCE.json').is_file():
        parser.error('Requires provenance-marked baseline Host file-rmap source')
    if args.export_patch:
        chunks, ledger = [], {}
        for name in FILES:
            before, after = source / name, dest / name
            old = before.read_text().splitlines(True) if before.exists() else []
            new = after.read_text().splitlines(True)
            chunks.extend(difflib.unified_diff(old, new,
                          fromfile='a/' + name if before.exists() else '/dev/null', tofile='b/' + name))
            ledger[name] = dict(before=digest(before), after=digest(after))
        PATCH.write_text(''.join(chunks))
        LEDGER.write_text(json.dumps(ledger, indent=2) + '\n')
    else:
        ledger = json.loads(LEDGER.read_text())
        asset = ROOT / 'code/host-native-ra/lineage_ra_policy.h'
        if digest(asset) != ledger['include/linux/lineage_ra_policy.h']['after']:
            raise RuntimeError('Range-policy test asset differs from the exported kernel patch')
        for name, hashes in ledger.items():
            if digest(source / name) != hashes['before']:
                raise RuntimeError(f'Baseline changed: {name}; refusing guessed patch application')
        if not dest.exists():
            dest.mkdir(parents=True)
            subprocess.run(['cp', '-a', '--reflink=auto', str(source) + '/.', str(dest)], check=True)
        if not all(digest(dest / name) == hashes['after'] for name, hashes in ledger.items()):
            if any(digest(dest / name) != hashes['before'] for name, hashes in ledger.items()):
                raise RuntimeError('Destination contains edits not matching baseline or complete overlay')
            cmd = ['patch', '--batch', '--forward', '-p1', '-i', str(PATCH)]
            subprocess.run(cmd + ['--dry-run'], cwd=dest, check=True)
            subprocess.run(cmd, cwd=dest, check=True)
        if any(digest(dest / name) != hashes['after'] for name, hashes in ledger.items()):
            raise RuntimeError('Patched source checksum verification failed')
    marker = dict(baseline=str(source), destination=str(dest),
                  baseline_rmap_provenance_sha256=digest(source / 'LINEAGE-RMAP-PROVENANCE.json'),
                  patch_sha256=digest(PATCH), files=json.loads(LEDGER.read_text()))
    (dest / 'LINEAGE-NATIVE-RA-PROVENANCE.json').write_text(json.dumps(marker, indent=2) + '\n')
    print(f'PASS: native readahead overlay prepared in {dest}; baseline untouched')


if __name__ == '__main__':
    main()
