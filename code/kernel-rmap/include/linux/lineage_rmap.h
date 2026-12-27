/* SPDX-License-Identifier: GPL-2.0 */
#ifndef _LINUX_LINEAGE_RMAP_H
#define _LINUX_LINEAGE_RMAP_H

#include <linux/types.h>

#define LINEAGE_FILE_RMAP_API 2
struct file;
struct folio;
struct address_space;
struct vm_area_struct;
struct rmap_walk_control;
struct lineage_rmap_registration;

/* Experimental API: the owning real VMA must remain at a fixed address,
 * reject splits/mremap/mprotect, and unregister at file_rmap_unlink before
 * page-table storage and the VMA can be freed. Sources must be immutable
 * regular files. Runs must cover the VMA exactly in ascending HVA order.
 * Registration holds inode write denial until unlink, and rejects existing
 * writable opens. This is not protection against privileged filesystem bypass.
 * This API does not implement general truncate/hwpoison handling. */
struct lineage_rmap_run {
	struct file *file;
	unsigned long address;
	unsigned long pages;
	pgoff_t pgoff;
};

struct lineage_rmap_registration *lineage_rmap_register(
	struct vm_area_struct *vma, const struct lineage_rmap_run *runs,
	unsigned int count);
/* The caller must keep peer registered for the duration of this call and
 * guarantee identical immutable routing (source, offset and run boundaries)
 * relative to each VMA's start. */
struct lineage_rmap_registration *lineage_rmap_reuse(
	struct vm_area_struct *vma, const struct lineage_rmap_registration *peer);
void lineage_rmap_unregister(struct lineage_rmap_registration *registration);

/* Internal MM entry point. Caller holds mapping->i_mmap_rwsem for read or
 * write. Returns false when the callback requests the entire walk to stop. */
bool lineage_rmap_walk(struct address_space *mapping, pgoff_t first,
	pgoff_t last, struct folio *folio, struct rmap_walk_control *rwc);

#endif
