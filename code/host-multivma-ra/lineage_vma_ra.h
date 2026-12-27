/* SPDX-License-Identifier: GPL-2.0 */
#ifndef _LINUX_LINEAGE_VMA_RA_H
#define _LINUX_LINEAGE_VMA_RA_H

#include <linux/moduleparam.h>
#include <linux/overflow.h>

/* Experiment-only opt-in on exact source inodes, not all host mmap users.
 * The controller changes the allowlist only while disabled and with no
 * experiment VMs alive. All 64 entries are written, zero-padding the list.
 * dev uses the kernel's internal dev_t encoding, not libc's st_dev encoding.
 */
static bool lineage_vma_ra;
static unsigned long lineage_vma_ra_dev;
static unsigned long lineage_vma_ra_inodes[64];
static atomic64_t lineage_vma_ra_calls = ATOMIC64_INIT(0);
static atomic64_t lineage_vma_ra_fallbacks = ATOMIC64_INIT(0);

module_param(lineage_vma_ra, bool, 0600);
MODULE_PARM_DESC(lineage_vma_ra,
	"Experimental private mmap readahead bounds; default off, inode allowlist required");
module_param(lineage_vma_ra_dev, ulong, 0600);
MODULE_PARM_DESC(lineage_vma_ra_dev, "Source filesystem internal dev_t; configure only while idle/off");
module_param_array_named(lineage_vma_ra_inodes, lineage_vma_ra_inodes, ulong, NULL, 0600);
MODULE_PARM_DESC(lineage_vma_ra_inodes, "64 source inode slots, zero padded; configure only while idle/off");

static int lineage_vma_ra_counter_get(char *buffer, const struct kernel_param *kp)
{
	return scnprintf(buffer, PAGE_SIZE, "%lld\n", atomic64_read(kp->arg));
}

static const struct kernel_param_ops lineage_vma_ra_counter_ops = {
	.get = lineage_vma_ra_counter_get,
};
module_param_cb(lineage_vma_ra_calls, &lineage_vma_ra_counter_ops,
	&lineage_vma_ra_calls, 0444);
module_param_cb(lineage_vma_ra_fallbacks, &lineage_vma_ra_counter_ops,
	&lineage_vma_ra_fallbacks, 0444);

static bool lineage_vma_ra_bounds(struct vm_fault *vmf,
		struct filemap_readahead_bounds *bounds)
{
	struct vm_area_struct *vma = vmf->vma;
	struct inode *inode;
	unsigned long alignment;
	unsigned int i;

	if (!READ_ONCE(lineage_vma_ra) || (vma->vm_flags & VM_SHARED))
		return false;
	inode = file_inode(vma->vm_file);
	if ((unsigned long)inode->i_sb->s_dev != READ_ONCE(lineage_vma_ra_dev))
		return false;
	for (i = 0; i < ARRAY_SIZE(lineage_vma_ra_inodes); i++) {
		unsigned long ino = READ_ONCE(lineage_vma_ra_inodes[i]);

		if (!ino)
			return false;
		if (ino == inode->i_ino)
			break;
	}
	if (i == ARRAY_SIZE(lineage_vma_ra_inodes))
		return false;

	alignment = mapping_min_folio_nrpages(vma->vm_file->f_mapping);
	bounds->start = vma->vm_pgoff;
	/* Do not introduce SIGBUS on a valid unaligned/large-folio mapping.
 * Such cases retain the original path and are counted, not hidden.
 */
	if (check_add_overflow(bounds->start, vma_pages(vma), &bounds->end) ||
	    bounds->end <= bounds->start ||
	    !IS_ALIGNED(bounds->start, alignment) ||
	    !IS_ALIGNED(bounds->end, alignment) ||
	    vmf->pgoff < bounds->start || vmf->pgoff >= bounds->end) {
		atomic64_inc(&lineage_vma_ra_fallbacks);
		return false;
	}
	atomic64_inc(&lineage_vma_ra_calls);
	return true;
}

#endif
