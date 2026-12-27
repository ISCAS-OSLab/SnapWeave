#!/usr/bin/env python3
"""Offline run-count/length profile of extent-derived reflink-folio manifests.

Does not open snapshot data or mmap anything. Includes default gaps and merges
affine same-source neighbors, following the native-runs construction rules.
Counts are setup runs, not measured live VMAs, resident pages or shared bytes.
"""
import argparse
import hashlib
import json
import sys
from pathlib import Path
import statistics

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "builder"))
from build_manifest import load_analysis_manifest


def runs_for_region(manifest, region):
    start, length = region['gpa'], region['length']
    end = start + length
    base = region.get('default', manifest.get('default'))
    sparse = base is not None
    selected = []
    for extent in manifest.get('overlays' if sparse else 'extents', []):
        left = max(start, extent['gpa'])
        right = min(end, extent['gpa'] + extent['length'])
        if left < right:
            selected.append((left - start, right - left, extent['source'],
                extent['source_offset'] + left - extent['gpa']))
    selected.sort()
    runs, cursor = [], 0
    for left, size, source, offset in selected:
        if left < cursor:
            raise ValueError('overlapping extents')
        if left > cursor:
            if base is None:
                raise ValueError('uncovered range without default')
            origin = base['source_offset'] + (start if 'default' not in region else 0)
            runs.append((cursor, left - cursor, base['source'], origin + cursor))
        runs.append((left, size, source, offset))
        cursor = left + size
    if cursor < length:
        if base is None:
            raise ValueError('uncovered tail without default')
        origin = base['source_offset'] + (start if 'default' not in region else 0)
        runs.append((cursor, length - cursor, base['source'], origin + cursor))
    merged = []
    for left, size, source, offset in runs:
        if size <= 0 or any(value % 4096 for value in (left, size, offset)):
            raise ValueError('invalid page alignment or length')
        if not 0 <= source < len(manifest['sources']):
            raise ValueError('invalid source ID')
        if merged:
            previous = merged[-1]
            if previous[0] + previous[1] == left and previous[2] == source and previous[3] + previous[1] == offset:
                merged[-1] = (previous[0], previous[1] + size, source, previous[3])
                continue
        merged.append((left, size, source, offset))
    return runs, merged


def profile(manifest):
    regions = manifest.get('regions')
    if not regions:
        raise ValueError('explicit RAM regions required; no size inference from sparse extents')
    raw, merged = [], []
    fingerprint = []
    for region in regions:
        before, after = runs_for_region(manifest, region)
        raw.extend(before)
        merged.extend(after)
        fingerprint.append((region['gpa'], region['length'], after))
    sizes = [run[1] for run in merged]
    return {
        'ram_mib': sum(region['length'] for region in regions) / 1048576,
        'source_count': len(manifest['sources']),
        'overlay_count': len(manifest.get('overlays', [])),
        'runs_before_coalescing': len(raw), 'native_run_count': len(merged),
        'median_run_kib': statistics.median(sizes) / 1024,
        'mean_run_kib': statistics.mean(sizes) / 1024,
        'single_page_runs': sum(size == 4096 for size in sizes),
        'runs_le_16k': sum(size <= 16384 for size in sizes),
        'runs_le_16k_byte_pct': 100 * sum(size for size in sizes if size <= 16384) / sum(sizes),
        'max_run_mib': max(sizes) / 1048576,
        'layout_sha256': hashlib.sha256(json.dumps([manifest['sources'], fingerprint], sort_keys=True).encode()).hexdigest(),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('inputs', nargs='+', type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    paths = set()
    for path in args.inputs:
        paths.update(path.rglob('*.json') if path.is_dir() else [path])
    rows, errors = [], []
    for path in sorted(paths):
        if path.name.endswith('.analysis.json'):
            continue  # Runtime JSON already points to this same analysis.
        try:
            with path.open() as handle:
                header = handle.read(1024)
                if 'reflink-folio/v1' not in header:
                    continue
                handle.seek(0)
                manifest = load_analysis_manifest(path)
            if manifest.get('format') != 'reflink-folio/v1':
                continue
            rows.append({'path': str(path.resolve()), **profile(manifest)})
        except (OSError, ValueError, KeyError) as error:
            errors.append({'path': str(path), 'error': str(error)})
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps({'format': 'manifest-run-profile/v1',
        'note': 'Offline setup runs, not observed VMAs or resident sharing; only extent-derived reflink-folio/v1 inputs.',
        'manifests': rows, 'errors': errors}, indent=2) + '\n')
    print('Profiled', len(rows), 'manifests;', len({row['layout_sha256'] for row in rows}), 'unique layouts;', len(errors), 'errors')
    print('JSON:', args.output)


if __name__ == '__main__':
    main()
