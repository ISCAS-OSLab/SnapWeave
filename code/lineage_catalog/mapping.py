# SPDX-License-Identifier: Apache-2.0
"""Real private host mappings consuming a catalog restore ticket.

The device backend exercises the deployed SnapWeave ioctl path; native uses
ordinary private file mmap per source run. Neither backend is a guest VM.
"""
import ctypes
import fcntl
import mmap
import os
from pathlib import Path
import struct

from .catalog import builder_module


def ioctl_number(direction, number, size=0):
    return (direction << 30) | (size << 16) | (0xC7 << 8) | number


class Mapping:
    def __init__(self, ticket, backend="device"):
        if backend not in ("device", "native"):
            raise ValueError("backend must be device or native")
        self.parts, self.backend, self.generation = [], backend, ticket.generation
        plan = builder_module().load_analysis_manifest(ticket.path)
        cursor = 0
        try:
            for region in plan["regions"]:
                if backend == "native":
                    for lo, hi, offset, source in builder_module().complete_native_runs(plan, region):
                        view = mmap.mmap(ticket.ordered_fds[source], hi - lo,
                                         mmap.MAP_PRIVATE, mmap.PROT_READ | mmap.PROT_WRITE, offset=offset)
                        self.parts.append((cursor + lo, cursor + hi, view))
                else:
                    self.parts.append((cursor, cursor + region["length"], self._device(ticket, region)))
                cursor += region["length"]
            self.size = cursor
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _device(ticket, region):
        fd = os.open("/dev/snapweave", os.O_RDWR | os.O_CLOEXEC)
        try:
            fcntl.ioctl(fd, ioctl_number(1, 1, 8), struct.pack("=Q", region["length"]))
            for number, source_fd in enumerate(ticket.ordered_fds):
                arg = bytearray(struct.pack("=iI", source_fd, 0))
                fcntl.ioctl(fd, ioctl_number(3, 2, 8), arg)
                if struct.unpack("=iI", arg)[1] != number:
                    raise RuntimeError("kernel assigned unexpected source ID")
            default = region["default"]
            fcntl.ioctl(fd, ioctl_number(1, 5, 16), struct.pack("=IIQ", default["source"], 0, default["source_offset"]))
            index = region["lookup_index"]
            data = Path(index["path"]).read_bytes()
            buffer = ctypes.create_string_buffer(data)
            version = {"lineage-index-file/v1": 1, "lineage-index-file/v2": 2}[index["format"]]
            arg = struct.pack("=QQIIII", ctypes.addressof(buffer), len(data), index["count"],
                              int(index["layout"] == "tree"), version, 0)
            fcntl.ioctl(fd, ioctl_number(1, 7, 32), arg)
            fcntl.ioctl(fd, ioctl_number(0, 4))
            return mmap.mmap(fd, region["length"], mmap.MAP_PRIVATE, mmap.PROT_READ | mmap.PROT_WRITE)
        finally:
            os.close(fd)

    def read(self, offset=0, size=None):
        size = self.size - offset if size is None else size
        if offset < 0 or size < 0 or offset + size > self.size:
            raise ValueError("read outside packed RAM")
        return b"".join(view[max(offset, lo) - lo:min(offset + size, hi) - lo]
                        for lo, hi, view in self.parts if lo < offset + size and hi > offset)

    def write(self, offset, data):
        if offset < 0 or offset + len(data) > self.size:
            raise ValueError("write outside packed RAM")
        for lo, hi, view in self.parts:
            start, end = max(offset, lo), min(offset + len(data), hi)
            if start < end:
                view[start - lo:end - lo] = data[start - offset:end - offset]

    def discard(self):
        # Discard private CoW modifications and host PTEs; do not globally drop
        # cache or claim that the next fault necessarily performs disk I/O.
        for _, _, view in self.parts:
            view.madvise(mmap.MADV_DONTNEED)

    def close(self):
        for _, _, view in self.parts:
            view.close()
        self.parts = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
