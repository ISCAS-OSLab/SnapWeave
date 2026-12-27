/* SPDX-License-Identifier: GPL-2.0 WITH Linux-syscall-note */
/*
 * Userspace ABI for the experimental SnapWeave mapping driver.
 *
 * A caller creates a private mapping from /dev/snapweave, registers a
 * small set of immutable source files, installs a non-overlapping GPA extent
 * map, seals it, and mmap(2)s one contiguous address range.  The module then
 * resolves a faulting address to a source file page without copying it into
 * an anonymous userspace buffer.
 */
#ifndef _UAPI_LINEAGE_RAM_H
#define _UAPI_LINEAGE_RAM_H

#include <linux/ioctl.h>
#include <linux/types.h>

#define LINEAGE_RAM_IOC_MAGIC 0xC7
#define LINEAGE_RAM_MAX_SOURCES 64
/*
 * A 2 GiB RAM image can contain 524288 pages.  Page-granular lineage can
 * therefore need at most 524288 source runs when every page alternates.
 * The prototype
 * keeps this bounded rather than accepting an unbounded ioctl stream.
 */
#define LINEAGE_RAM_MAX_EXTENTS 262144

struct snapweave_size {
	__u64 bytes;
};

/* fd is consumed only as a reference: ownership remains with userspace. */
struct snapweave_source {
	__s32 fd;
	__u32 source_id;
};

/*
 * The source offset is deliberately explicit.  Initial Cube deltas can use
 * GPA-preserving sparse files (source_offset == gpa_offset), while a later
 * compacted delta format may pack pages densely without changing this ABI.
 */
struct snapweave_extent {
	__u64 gpa_offset;
	__u64 bytes;
	__u64 source_offset;
	__u32 source_id;
	__u32 reserved;
};

/*
 * Atomically append a sorted, non-overlapping array of extents.  The pointer
 * is valid only for the ioctl call; the driver copies the records into its
 * private context before returning.
 */
struct snapweave_extent_batch {
	__u64 extents;
	__u32 count;
	__u32 reserved;
};

/* Default mapping used for every GPA not covered by an override extent. */
struct snapweave_default {
	__u32 source_id;
	__u32 reserved;
	__u64 source_offset;
};

/* v2 uses five little-endian u32 fields: start in 4 KiB pages, page count,
 * source offset in pages, source ID and rank. v1 uses 32-byte keys: start, end, source_offset (u64),
 * source_id, sorted_index (u32). Array: count keys. Tree: ceil(count/3)
 * implicit four-way nodes, three keys per node; empty key rank == count.
 * Mode must match lookup_btree. No online sorting or tree construction.
 */
struct snapweave_index {
	__u64 data;
	__u64 bytes;
	__u32 count;
	__u32 layout; /* 0: sorted array, 1: static four-way tree */
	__u32 version; /* index encoding: 1 or 2 */
	__u32 reserved;
};
#define LINEAGE_RAM_LOAD_INDEX \
	_IOW(LINEAGE_RAM_IOC_MAGIC, 0x07, struct snapweave_index)

/* Acquire a sealed, shared layout from a file-backed offline index. Sources
 * points to nr_sources signed 32-bit readable file descriptors, in source-ID
 * order. All FDs remain caller-owned. Requires a fresh device FD and a default.
 * The kernel denies writes and writable mmap to the index inode for the entire
 * cached/active layout lifetime. A writable/open-for-write index is rejected.
 * Cache identity includes index inode, source inodes/sizes/order, defaults,
 * size, index geometry and filesystem credentials. No pathname or user cookie
 * is trusted. On success this device FD can mmap the layout immediately.
 */
#define LINEAGE_RAM_LAYOUT_HIT 1U
struct snapweave_layout {
	__u64 bytes;
	__u64 sources;
	__u64 default_source_offset;
	__u64 index_bytes;
	__s32 index_fd;
	__u32 nr_sources;
	__u32 count;
	__u32 layout;
	__u32 default_source;
	__u32 flags; /* input: 0; output: LINEAGE_RAM_LAYOUT_HIT or 0 */
	__u32 version; /* index encoding: 1 or 2 */
	__u32 reserved;
};
#define LINEAGE_RAM_ACQUIRE_LAYOUT \
	_IOWR(LINEAGE_RAM_IOC_MAGIC, 0x08, struct snapweave_layout)
/* Drop cache-owned references for the caller's fsuid/fsgid. Active VMAs and
 * device FDs remain valid and keep their index write protection until closed.
 */
#define LINEAGE_RAM_CLEAR_LAYOUT_CACHE _IO(LINEAGE_RAM_IOC_MAGIC, 0x09)

#define LINEAGE_RAM_SET_SIZE \
	_IOW(LINEAGE_RAM_IOC_MAGIC, 0x01, struct snapweave_size)
#define LINEAGE_RAM_ADD_SOURCE \
	_IOWR(LINEAGE_RAM_IOC_MAGIC, 0x02, struct snapweave_source)
#define LINEAGE_RAM_ADD_EXTENT \
	_IOW(LINEAGE_RAM_IOC_MAGIC, 0x03, struct snapweave_extent)
#define LINEAGE_RAM_ADD_EXTENTS_BATCH \
	_IOW(LINEAGE_RAM_IOC_MAGIC, 0x06, struct snapweave_extent_batch)
#define LINEAGE_RAM_SET_DEFAULT \
	_IOW(LINEAGE_RAM_IOC_MAGIC, 0x05, struct snapweave_default)
#define LINEAGE_RAM_SEAL \
	_IO(LINEAGE_RAM_IOC_MAGIC, 0x04)

#endif /* _UAPI_LINEAGE_RAM_H */
