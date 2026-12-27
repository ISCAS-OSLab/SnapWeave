#!/usr/bin/env python3
"""Small real-ioctl correctness check; never loads/reloads a module or runs Cube.

Default is a plan. --execute requires the new module and no active device users.
It clears cache-owned references for this fsuid/fsgid, including prior idle ones.
Uses only temporary two-page files; does not drop page caches or change policy.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import ctypes
import errno
import fcntl
import json
import mmap
import os
from pathlib import Path
import struct
import tempfile


class Layout(ctypes.Structure):
    _fields_ = [(name, kind) for name, kind in (
        ('bytes', ctypes.c_uint64), ('sources', ctypes.c_uint64),
        ('default_source_offset', ctypes.c_uint64), ('index_bytes', ctypes.c_uint64),
        ('index_fd', ctypes.c_int32), ('nr_sources', ctypes.c_uint32),
        ('count', ctypes.c_uint32), ('layout', ctypes.c_uint32),
        ('default_source', ctypes.c_uint32), ('flags', ctypes.c_uint32),
        ('version', ctypes.c_uint32), ('reserved', ctypes.c_uint32))]


ACQUIRE = (3 << 30) | (64 << 16) | (0xc7 << 8) | 8
CLEAR = (0xc7 << 8) | 9


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def expect_error(action, errors):
    try:
        action()
    except OSError as error:
        require(error.errno in errors, f'unexpected errno {error.errno}: {error}')
    else:
        raise RuntimeError('operation unexpectedly succeeded')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--execute', action='store_true')
    args = parser.parse_args()
    if not args.execute:
        print('Plan: miss/hit, concurrent acquire, content/CoW isolation, source/index identity, '
              'write denial, invalid input rollback, eviction and active-layout cache clear. '
              'No module or service changes. Use --execute only after installing the new module.')
        return
    require(ctypes.sizeof(Layout) == 64 and struct.calcsize('P') == 8, '64-bit UAPI required')
    params = Path('/sys/module/snapweave')
    require((params/'parameters/layout_cache_hits').exists(), 'new shared-layout module required')
    require((params/'refcnt').read_text().strip() == '0', 'active module users; refusing validation')
    tree = (params/'parameters/lookup_btree').read_text().strip() == 'Y'
    page = os.sysconf('SC_PAGE_SIZE')
    length = 2 * page
    mappings, devices, opened = [], [], []
    control = os.open('/dev/snapweave', os.O_RDWR)
    try:
        with tempfile.TemporaryDirectory(prefix='lineage-layout-') as directory:
            directory = Path(directory)
            paths = [directory/'base', directory/'overlay', directory/'other']
            for path, value in zip(paths, (b'A', b'B', b'C')):
                path.write_bytes(value * length)
            source_fds = [os.open(path, os.O_RDONLY) for path in paths]
            opened.extend(source_fds)
            keys = struct.pack('<IIIII', page // 4096, page // 4096, page // 4096, 1, 0)
            if tree:
                keys += struct.pack('<IIIII', 0, 0, 0, 0, 1) * 2
            index_path = directory/'index'
            index_path.write_bytes(keys)
            index_fd = os.open(index_path, os.O_RDONLY)
            opened.append(index_fd)

            def acquire(sources=source_fds[:2], idx=index_fd, count=1, flags=0, keep=True):
                fds = (ctypes.c_int32 * len(sources))(*sources)
                request = Layout(bytes=length, sources=ctypes.addressof(fds),
                                 index_bytes=len(keys), index_fd=idx,
                                 nr_sources=len(sources), count=count, layout=int(tree),
                                 default_source=0, flags=flags, version=2)
                dev = os.open('/dev/snapweave', os.O_RDWR)
                try:
                    result = bytearray(request)
                    fcntl.ioctl(dev, ACQUIRE, result, True)
                    response = Layout.from_buffer_copy(result)
                    if keep:
                        devices.append(dev)
                        return dev, response.flags
                    return response.flags
                finally:
                    if not keep or dev not in devices:
                        os.close(dev)

            def mapping(dev):
                result = mmap.mmap(dev, length, flags=mmap.MAP_PRIVATE,
                                   prot=mmap.PROT_READ | mmap.PROT_WRITE)
                mappings.append(result)
                return result

            first, hit = acquire()
            require(hit == 0, 'new index must miss')
            second, hit = acquire()
            require(hit == 1, 'same inode/layout must hit')
            a, b = mapping(first), mapping(second)
            require(a[:] == b'A'*page + b'B'*page and b[:] == a[:], 'source routing')
            a[0], a[page] = ord('X'), ord('Y')
            require(b[0] == ord('A') and b[page] == ord('B'), 'CoW isolation')
            require(os.pread(source_fds[0], 1, 0) == b'A' and
                    os.pread(source_fds[1], 1, page) == b'B', 'source changed by CoW')
            with ThreadPoolExecutor(max_workers=8) as pool:
                require(all(pool.map(lambda _: acquire(keep=False) == 1, range(16))),
                        'concurrent warm acquires must hit')
            cold_path = directory/'cold-burst'
            cold_path.write_bytes(keys)
            cold_fd = os.open(cold_path, os.O_RDONLY)
            opened.append(cold_fd)
            with ThreadPoolExecutor(max_workers=8) as pool:
                hits = list(pool.map(lambda _: acquire(idx=cold_fd, keep=False), range(16)))
            require(hits.count(0) == 1 and hits.count(1) == 15,
                    'cold concurrent acquires must construct exactly once')
            expect_error(lambda: acquire(flags=1), (errno.EINVAL,))
            expect_error(lambda: acquire(sources=[-1, source_fds[1]]), (errno.EBADF,))
            expect_error(lambda: acquire(count=2), (errno.EINVAL,))
            dev, hit = acquire(sources=[source_fds[0], source_fds[2]])
            require(hit == 0 and mapping(dev)[page] == ord('C'), 'source identity aliased')
            replacement = directory/'replacement'
            replacement.write_bytes(keys)
            os.replace(replacement, index_path)
            replacement_fd = os.open(index_path, os.O_RDONLY)
            opened.append(replacement_fd)
            _, hit = acquire(idx=replacement_fd)
            require(hit == 0, 'path replacement must miss')
            expect_error(lambda: os.open(index_path, os.O_WRONLY), (errno.ETXTBSY,))

            # Rejected malformed indices must leave no cache or write-denial pin.
            bad = directory/'bad'
            bad.write_bytes(b'\0' * len(keys))
            bad_fd = os.open(bad, os.O_RDONLY)
            opened.append(bad_fd)
            expect_error(lambda: acquire(idx=bad_fd), (errno.EINVAL,))
            with bad.open('r+b') as file:
                file.write(keys)
            writer = os.open(bad, os.O_RDWR)
            try:
                expect_error(lambda: acquire(idx=bad_fd), (errno.ETXTBSY,))
                writable = mmap.mmap(writer, len(keys), flags=mmap.MAP_SHARED,
                                     prot=mmap.PROT_READ | mmap.PROT_WRITE)
            finally:
                os.close(writer)
            try:
                expect_error(lambda: acquire(idx=bad_fd), (errno.ETXTBSY, errno.EBUSY))
            finally:
                writable.close()

            # Exercise the fixed 16-entry LRU while retaining active mappings.
            for number in range(17):
                path = directory/f'eviction-{number}'
                path.write_bytes(keys)
                fd = os.open(path, os.O_RDONLY)
                try:
                    require(acquire(idx=fd, keep=False) == 0, 'distinct index must miss')
                finally:
                    os.close(fd)
            _, hit = acquire()
            require(hit == 0, 'evicted layout must rebuild safely')
            fcntl.ioctl(control, CLEAR)
            b.madvise(mmap.MADV_DONTNEED)
            require(b[page] == ord('B') and a[page] == ord('Y'), 'clear broke active VMA')
            expect_error(lambda: os.open(index_path, os.O_WRONLY), (errno.ETXTBSY,))
            # Drop device FDs first: the VMAs alone must pin the layout.
            for fd in devices:
                os.close(fd)
            devices.clear()
            b.madvise(mmap.MADV_DONTNEED)
            require(b[0] == ord('A'), 'closing device broke VMA')
            for item in mappings:
                item.close()
            mappings.clear()
            with index_path.open('r+b') as file:
                file.write(keys)
            print(json.dumps(dict(status='PASS', layout='tree' if tree else 'array',
                                  tests='content, CoW, concurrency, identity, denial, rollback, LRU, lifetime')))
    finally:
        for item in mappings:
            item.close()
        for fd in devices + opened:
            os.close(fd)
        try:
            fcntl.ioctl(control, CLEAR)
        finally:
            os.close(control)


if __name__ == '__main__':
    main()
