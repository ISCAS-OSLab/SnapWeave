"""Cold-cache checks and baseline-relative Cube parent cgroup measurements."""
import ctypes
import os
from pathlib import Path
import statistics
import time
from typing import Any


def cache_state(path):
    """mincore via PROT_NONE; never read/fault snapshot file data."""
    page_size = os.sysconf('SC_PAGE_SIZE')
    with open(path, 'rb') as stream:
        size = os.fstat(stream.fileno()).st_size
        if size == 0:
            return dict(file_pages=0, resident_pages=0)
        libc = ctypes.CDLL(None, use_errno=True)
        libc.mmap.restype = ctypes.c_void_p
        libc.mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int,
                              ctypes.c_int, ctypes.c_int, ctypes.c_longlong]
        libc.mincore.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p]
        libc.munmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
        address = libc.mmap(None, size, 0, 2, stream.fileno(), 0)
        if address == ctypes.c_void_p(-1).value:
            raise OSError(ctypes.get_errno(), 'mmap PROT_NONE failed')
        try:
            pages = (size + page_size - 1) // page_size
            vector = (ctypes.c_ubyte * pages)()
            if libc.mincore(address, size, vector):
                raise OSError(ctypes.get_errno(), 'mincore failed')
            return dict(file_pages=pages, resident_pages=sum(bool(v & 1) for v in vector))
        finally:
            libc.munmap(address, size)


def host_sample(sources):
    if os.sysconf('SC_PAGE_SIZE') != 4096:
        raise RuntimeError('This experiment requires 4 KiB base pages')
    result = dict(monotonic_begin=time.monotonic())
    result['sources'] = {name: cache_state(name) for name in map(str, sources)}
    result['source_cache_bytes'] = sum(s['resident_pages'] for s in result['sources'].values()) * 4096
    result['meminfo_bytes'] = {}
    for line in Path('/proc/meminfo').read_text().splitlines():
        name, value = line.split(':', 1)
        fields = value.split()
        if len(fields) == 2 and fields[1] == 'kB':
            result['meminfo_bytes'][name] = int(fields[0]) * 1024
    info = result['meminfo_bytes']
    result['host_nonfree_bytes'] = info['MemTotal'] - info['MemFree']
    parent = Path('/sys/fs/cgroup/cube_sandbox')
    if not (parent / 'memory.current').exists():
        raise RuntimeError(f'Missing Cube parent cgroup memory counter under {parent}')
    result['parent_cgroup'] = dict(path=str(parent),
            memory_current=int((parent / 'memory.current').read_text()),
            memory_stat={k: int(v) for k, v in
                         (line.split() for line in (parent / 'memory.stat').read_text().splitlines())})
    result['monotonic_end'] = time.monotonic()
    return result


def cold_baseline(sources):
    baseline = host_sample(sources)
    warm = [f"{path}: {state['resident_pages']} resident pages"
            for path, state in baseline["sources"].items() if state["resident_pages"]]
    if warm:
        raise RuntimeError("Source cohort not cold after dropping host page cache: " + ", ".join(warm))
    return baseline


def summarize_series(
    samples: list[dict[str, Any]], values: list[float]
) -> dict[str, float]:
    area = 0.0
    for left, right, left_value, right_value in zip(
        samples, samples[1:], values, values[1:]
    ):
        duration = float(right["elapsed_seconds"]) - float(left["elapsed_seconds"])
        area += duration * (left_value + right_value) / 2
    return {
        "initial_mib": values[0] if values else 0.0,
        "final_mib": values[-1] if values else 0.0,
        "peak_mib": max(values, default=0.0),
        "mean_sample_mib": statistics.mean(values) if values else 0.0,
        "area_mib_seconds": area,
    }


def extra_summary(samples, baseline):
    def metric(name, getter):
        values = [getter(s['host_memory']) / 2**20 for s in samples]
        duration = samples[-1]['elapsed_seconds'] - samples[0]['elapsed_seconds']
        row = summarize_series(samples, values)
        row['time_weighted_mean_mib'] = row['area_mib_seconds'] / duration if duration > 0 else values[-1]
        row['final_mib'] = values[-1]
        return name, row
    result = dict([metric('source_cache', lambda x: x['source_cache_bytes']),
                   metric('host_nonfree_delta', lambda x: x['host_nonfree_bytes'] - baseline['host_nonfree_bytes'])])
    if baseline['parent_cgroup'] and all(s['host_memory']['parent_cgroup'] for s in samples):
        result.update([metric('parent_cgroup_current_delta', lambda x:
            x['parent_cgroup']['memory_current'] - baseline['parent_cgroup']['memory_current'])])
    return result


def savings_vs_cube(cube, current):
    return {key.removesuffix("_mib"): 100 * (cube[key] - current[key]) / cube[key] if cube[key] > 0 else None
            for key in ("time_weighted_mean_mib", "final_mib")}
