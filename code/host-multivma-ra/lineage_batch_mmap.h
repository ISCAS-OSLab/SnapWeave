/* SPDX-License-Identifier: GPL-2.0 WITH Linux-syscall-note */
#ifndef _UAPI_LINEAGE_BATCH_MMAP_H
#define _UAPI_LINEAGE_BATCH_MMAP_H

#include <linux/ioctl.h>
#include <linux/types.h>

#define LINEAGE_BATCH_MMAP_VERSION 1
#define LINEAGE_BATCH_MAX_SOURCES 64
#define LINEAGE_BATCH_MAX_RUNS 262144

struct lineage_batch_source {
	__s32 fd;
	__u32 reserved;
};

struct lineage_batch_run {
	__u64 offset;
	__u64 length;
	__u64 file_offset;
	__u32 source;
	__u32 reserved;
};

/* Native 64-bit callers only. Source/run arrays are copied before mmap_lock.
 * flags must be zero: private, RW, fixed, noreserve, demand-paged mappings.
 * base/length identify a caller-owned anonymous reservation, fully covered by
 * the ordered runs. On installation failure the entire span is unmapped, NOT
 * restored to its previous contents. On input validation failure it is intact.
 * The caller must exclude concurrent access to its target span and must munmap
 * the span on any error (including a final output copy fault).
 */
struct lineage_batch_mmap {
	__u32 version;
	__u32 nr_sources;
	__u32 nr_runs;
	__u32 flags;
	__u64 sources;
	__u64 runs;
	__u64 base;
	__u64 length;
	__u64 mapped_runs;
	__u64 validate_ns;
	__u64 lock_wait_ns;
	__u64 map_ns;
};

#define LINEAGE_BATCH_MMAP _IOWR('L', 0x40, struct lineage_batch_mmap)

#endif
