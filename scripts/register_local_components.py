#!/usr/bin/env python3
"""Register live research components under distinct content identities.

Dry-run by default. Run with sudo --execute before creating a NEW template.
Existing inventory and templates are never overwritten.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import time

TOOLBOX = Path('/usr/local/services/cubetoolbox')
INVENTORY = Path('/data/cubelet/root/component_versions')
COMPONENTS = {
    'cube-shim': ('containerd-shim-cube-rs', 'cube-runtime'),
    'cube-image': ('guest-image',),
    'cube-agent': ('cube-agent',),
}


def digest_tree(root):
    digest = hashlib.sha256()
    for path in sorted(root.rglob('*')):
        if path.is_dir() or path.name in ('version', 'version.json'):
            continue
        digest.update(str(path.relative_to(root)).encode() + b'\0')
        if path.is_symlink():
            digest.update(os.readlink(path).encode())
        else:
            with path.open('rb') as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b''):
                    digest.update(block)
    return digest.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--execute', action='store_true')
    parser.add_argument('--component', choices=tuple(COMPONENTS), action='append',
                        help='register only selected component(s); default registers all')
    args = parser.parse_args()
    if args.execute and os.geteuid() != 0:
        parser.error('--execute requires sudo')
    # Validate every source before modifying inventory or live metadata.
    plan = []
    for name, keys in COMPONENTS.items():
        if args.component and name not in args.component:
            continue
        source = TOOLBOX / name
        if not source.is_dir():
            raise SystemExit(f'Missing component: {source}')
        full_digest = digest_tree(source)
        version = 'research-' + full_digest[:24]
        destination = INVENTORY / name / version
        if destination.exists() and digest_tree(destination) != full_digest:
            raise SystemExit(f'Inventory collision: {destination}')
        metadata = {'schema_version': 1, 'components': {
            key: {'version': version} for key in keys
        }}
        plan.append((source, destination, metadata))
        print(f'{name}: {version}', flush=True)
    if not args.execute:
        print('Dry-run. Execute with sudo and --execute to register components.')
        return
    backup_root = TOOLBOX / '.backup'
    backup_root.mkdir(parents=True, exist_ok=True)
    backup = Path(tempfile.mkdtemp(
        prefix=time.strftime('component-identities-%Y%m%d-%H%M%S-'), dir=backup_root))
    for source, destination, metadata in plan:
        if not destination.exists():
            destination.parent.mkdir(parents=True, exist_ok=True)
            # Stage beside the final directory so rename is atomic on this FS.
            stage = Path(tempfile.mkdtemp(prefix='.register-', dir=destination.parent))
            shutil.copytree(source, stage, dirs_exist_ok=True, symlinks=True)
            (stage / 'version.json').write_text(json.dumps(metadata, indent=2) + '\n')
            stage.rename(destination)
        live_metadata = source / 'version.json'
        if live_metadata.exists():
            shutil.copy2(live_metadata, backup / (source.name + '-version.json'))
        else:
            (backup / (source.name + '-version.json.absent')).touch()
        staged_metadata = source / f'.version.json.{os.getpid()}'
        staged_metadata.write_text(json.dumps(metadata, indent=2) + '\n')
        staged_metadata.replace(live_metadata)
    print(f'Registered. Metadata backup: {backup}')
    print('Create a NEW template; old template bindings remain unchanged.')


if __name__ == '__main__':
    main()
