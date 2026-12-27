#!/usr/bin/env python3
"""Refresh explicit selected-file edits, patch and hashes; preserve unknown edits."""
import argparse
import difflib
import hashlib
import json
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--prepared-cube', type=Path, required=True)
    parser.add_argument('--overlay-only', action='store_true',
                        help='use prepared repo only for pinned base reads; do not alter its worktree')
    parser.add_argument('files', nargs='+')
    args = parser.parse_args()
    prepared = args.prepared_cube.resolve()
    lock_path = ROOT / 'provenance/source-lock.json'
    lock = json.loads(lock_path.read_text())
    base = lock['base_commit']
    if subprocess.check_output(['git', '-C', str(prepared), 'rev-parse', 'HEAD'], text=True).strip() != base:
        raise SystemExit('Unexpected prepared base')
    selected = lock['selected_cube_files']
    if not set(args.files) <= set(selected):
        raise SystemExit('Only already-selected files can be refreshed')
    overlay = ROOT / 'code/cube-overlay'
    # Validate every file before writing any file.
    for name, record in selected.items():
        if args.overlay_only:
            if name not in args.files and hashlib.sha256((overlay / name).read_bytes()).hexdigest() != record['artifact_sha256']:
                raise SystemExit('Unlisted overlay edit: ' + name)
            continue
        current = hashlib.sha256((prepared / name).read_bytes()).hexdigest()
        if current != record['artifact_sha256']:
            raise SystemExit('Unknown prepared-tree edit: ' + name)
        if name not in args.files and hashlib.sha256((overlay / name).read_bytes()).hexdigest() != current:
            raise SystemExit('Unlisted overlay edit: ' + name)
    patch = []
    for name, record in sorted(selected.items()):
        present = subprocess.run(['git','-C',str(prepared),'cat-file','-e',base+':'+name],capture_output=True)
        before = subprocess.check_output(['git', '-C', str(prepared), 'show', base + ':' + name]) if present.returncode == 0 else b''
        after = (overlay / name).read_bytes()
        before_sha = hashlib.sha256(before).hexdigest() if present.returncode == 0 else None
        if before_sha != record['base_sha256']:
            raise SystemExit('Base hash mismatch: ' + name)
        patch.append('diff --git a/' + name + ' b/' + name + '\n')
        if present.returncode != 0:
            patch.append('new file mode 100644\n')
        patch.extend(difflib.unified_diff(before.decode().splitlines(True), after.decode().splitlines(True),
            fromfile='a/' + name if present.returncode == 0 else '/dev/null', tofile='b/' + name))
    for name in args.files:
        data = (overlay / name).read_bytes()
        if not args.overlay_only:
            (prepared / name).write_bytes(data)
        selected[name]['artifact_sha256'] = hashlib.sha256(data).hexdigest()
    patch_text = ''.join(patch)
    (ROOT / 'patches/snapweave-cube.patch').write_text(patch_text)
    lock_path.write_text(json.dumps(lock, indent=2) + '\n')
    if not args.overlay_only:
        (prepared / 'ARTIFACT-PROVENANCE.json').write_text(json.dumps({
            'base_commit': base, 'patch_sha256': hashlib.sha256(patch_text.encode()).hexdigest()}, indent=2) + '\n')
    print('Refreshed: ' + ', '.join(args.files))


if __name__ == '__main__':
    main()
