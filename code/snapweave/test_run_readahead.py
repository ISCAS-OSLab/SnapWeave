#!/usr/bin/env python3
"""Root-run bounded-cache-fill + non-affine source offset + PFN/CoW regression.

Only creates/removes its own temporary fixture directory. No global cache drop.
Use --source-dir on a disk-backed filesystem (the experiment uses XFS).
"""
import argparse
import ctypes
import fcntl
import mmap
import os
from pathlib import Path
import struct
import tempfile

PAGE = 4096
libc = ctypes.CDLL(None, use_errno=True)
libc.mmap.restype = ctypes.c_void_p
libc.mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int,
                      ctypes.c_int, ctypes.c_int, ctypes.c_longlong]
libc.mincore.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p]
libc.munmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t]


def resident(fd, pages=128):
    size = pages * PAGE
    address = libc.mmap(None, size, 0, mmap.MAP_PRIVATE, fd, 0)
    if address == ctypes.c_void_p(-1).value:
        raise OSError(ctypes.get_errno(), 'mmap source')
    try:
        vector = (ctypes.c_ubyte * pages)()
        if libc.mincore(address, size, vector):
            raise OSError(ctypes.get_errno(), 'mincore source')
        return {i for i, value in enumerate(vector) if value & 1}
    finally:
        libc.munmap(address, size)


def request(fd, number, data, direction=1):
    payload = bytearray(data)
    fcntl.ioctl(fd, (direction << 30) | (len(payload) << 16) | (0xc7 << 8) | number, payload)
    return payload


def make_source(work, name, byte):
    path = Path(work) / name
    # file-rmap registers immutable sources: FMODE_WRITE descriptors are
    # rejected, and deny_write_access also rejects ANY outstanding writer.
    # Finish/close the fixture writer before opening the registered FD.
    with path.open('xb') as stream:
        stream.write(byte * (128 * PAGE))
        stream.flush()
        os.fsync(stream.fileno())
    return os.open(path, os.O_RDONLY)


def make_mapping(a, b):
    device = os.open('/dev/snapweave', os.O_RDWR)
    try:
        request(device, 1, struct.pack('=Q', 32 * PAGE))
        aid = struct.unpack('=iI', request(device, 2, struct.pack('=iI', a, 0), 3))[1]
        bid = struct.unpack('=iI', request(device, 2, struct.pack('=iI', b, 0), 3))[1]
        request(device, 5, struct.pack('=IIQ', bid, 0, 16 * PAGE))
        # Prebuild the selected representation before asking the kernel to seal.
        mode = Path('/sys/module/snapweave/parameters/lookup_btree')
        tree = mode.exists() and mode.read_text().strip() == 'Y'
        key = struct.pack('<QQQII', 8 * PAGE, 16 * PAGE, 64 * PAGE, aid, 0)
        packed = key + (struct.pack('<QQQII', 0, 0, 0, 0, 1) * 2 if tree else b'')
        storage = ctypes.create_string_buffer(packed)
        request(device, 7, struct.pack('=QQIIII', ctypes.addressof(storage), len(packed), 1, int(tree), 1, 0))
        fcntl.ioctl(device, (0xc7 << 8) | 4)
        # SEAL is idempotent, including tree contexts that freed staging data.
        fcntl.ioctl(device, (0xc7 << 8) | 4)
        return mmap.mmap(device, 32 * PAGE, flags=mmap.MAP_PRIVATE,
                         prot=mmap.PROT_READ | mmap.PROT_WRITE)
    finally:
        os.close(device)


def pfn(mapping, page):
    address = ctypes.addressof(ctypes.c_char.from_buffer(mapping)) + page * PAGE
    with open('/proc/self/pagemap', 'rb', buffering=0) as stream:
        stream.seek(address // PAGE * 8)
        entry, = struct.unpack('=Q', stream.read(8))
    if not entry & (1 << 63) or not entry & ((1 << 55) - 1):
        raise RuntimeError('PFN unavailable; run as root with CAP_SYS_ADMIN')
    return entry & ((1 << 55) - 1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-dir', type=Path, required=True)
    parser.add_argument('--policy', choices=('bounded', 'native'), default='bounded')
    args = parser.parse_args()
    if os.geteuid() or os.sysconf('SC_PAGE_SIZE') != PAGE:
        raise SystemExit('Requires root and 4 KiB base pages')
    params = Path('/sys/module/snapweave/parameters')
    if not (params / 'lookup_prebuilt_seals').exists():
        raise SystemExit('Reload the offline-index module before this validation')
    selected = 'enable_native_run_readahead' if args.policy == 'native' else 'enable_run_readahead'
    if (params / selected).read_text().strip() != 'Y':
        raise SystemExit(f'Requires {selected}=Y')
    if args.policy == 'native' and (params / 'enable_run_readahead').read_text().strip() != 'N':
        raise SystemExit('Native test must not enable legacy bounded prefetch')
    if (params / 'disable_readahead').read_text().strip() != 'N':
        raise SystemExit('Requires disable_readahead=N')
    baseline = int((params.parent / 'refcnt').read_text())
    if baseline:
        raise SystemExit('Stop existing SnapWeave sandboxes first; expected refcnt=0')
    with tempfile.TemporaryDirectory(prefix='lineage-ra-test-', dir=args.source_dir) as work:
        fds = []
        try:
            for name, byte in [('a', b'A'), ('b', b'B')]:
                fd = make_source(work, name, byte)
                fds.append(fd)
                os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
                if resident(fd):
                    raise RuntimeError('Fixture cache is not cold (use a disk-backed filesystem)')
            a, b = fds
            with make_mapping(a, b) as guest:
                for page in (16, 8, 7):
                    expected = ord('A') if 8 <= page < 16 else ord('B')
                    assert guest[page * PAGE] == expected
                for page in range(32):
                    assert guest[page * PAGE] == (ord('A') if 8 <= page < 16 else ord('B'))
                cache_a, cache_b = resident(a), resident(b)
                assert cache_a <= set(range(64, 72)), sorted(cache_a)
                assert cache_b <= set(range(16, 24)) | set(range(32, 48)), sorted(cache_b)
                assert 64 in cache_a and 32 in cache_b
                with make_mapping(a, b) as sibling:
                    assert sibling[16 * PAGE] == ord('B')
                    assert pfn(guest, 16) == pfn(sibling, 16)
                    guest[16 * PAGE] = ord('Z')
                    assert sibling[16 * PAGE] == ord('B')
                    assert pfn(guest, 16) != pfn(sibling, 16)
                    assert os.pread(b, 1, 32 * PAGE) == b'B'
                print(f'PASS: cache A pages={sorted(cache_a)}; B pages={sorted(cache_b)}; no out-of-run fill; PFN sharing/CoW correct')
        finally:
            for fd in fds:
                os.close(fd)
    assert int((params.parent / 'refcnt').read_text()) == baseline
    print('PASS: refcnt returned to 0')


if __name__ == '__main__':
    main()
