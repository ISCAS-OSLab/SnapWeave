#!/usr/bin/env python3
"""Set CubeProxy Compose nofile limits; the caller handles backup and restart."""
import argparse
import os
from pathlib import Path

DEFAULT_DIR = Path('/usr/local/services/cubetoolbox/cubeproxy')
NOFILE = 262144
BLOCK = ('    ulimits:\n'
         '      nofile:\n'
         f'        soft: {NOFILE}\n'
         f'        hard: {NOFILE}\n')
FILES = ('docker-compose.yaml.template', 'docker-compose.yaml')


def configure(directory, execute=False):
    plan = []
    for name in FILES:
        path = directory / name
        text = path.read_text()
        if BLOCK in text:
            continue
        if '    ulimits:' in text:
            raise ValueError(f'Existing custom ulimits require inspection: {path}')
        anchor = '    network_mode: host\n'
        if text.count(anchor) != 1:
            raise ValueError(f'Unexpected compose layout: {path}')
        plan.append((path, text.replace(anchor, anchor + BLOCK)))
    # Validate both inputs before changing either file.
    if execute:
        for path, text in plan:
            path.write_text(text)
    return [path for path, _ in plan]


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--proxy-dir', type=Path, default=DEFAULT_DIR)
    parser.add_argument('--execute', action='store_true')
    args = parser.parse_args()
    if args.execute and os.geteuid() != 0:
        parser.error('--execute requires sudo')
    try:
        changed = configure(args.proxy_dir, args.execute)
    except (ValueError, OSError) as error:
        parser.exit(1, f'{error}\n')
    print(f'CubeProxy nofile={NOFILE}; {len(changed)} file(s) '
          + ('updated' if args.execute else 'would be updated (dry-run)'))
