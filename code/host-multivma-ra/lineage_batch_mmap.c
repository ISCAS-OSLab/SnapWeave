// SPDX-License-Identifier: GPL-2.0
/* Experimental bulk ordinary-file mmap, built into the host kernel.
 * No replacement fault/CoW/rmap implementation: do_mmap creates normal VMAs.
 * Separate from /dev/snapweave so the baseline needs no SnapWeave ioctl.
 */
#include <linux/file.h>
#include <linux/fsnotify.h>
#include <linux/init.h>
#include <linux/ktime.h>
#include <linux/miscdevice.h>
#include <linux/mm.h>
#include <linux/mman.h>
#include <linux/overflow.h>
#include <linux/security.h>
#include <linux/slab.h>
#include <linux/uaccess.h>
#include <linux/userfaultfd_k.h>
#include <uapi/linux/lineage_batch_mmap.h>

static long lineage_batch_ioctl(struct file *unused, unsigned int cmd,
				unsigned long arg)
{
	const unsigned long prot = PROT_READ | PROT_WRITE;
	const unsigned long flags = MAP_PRIVATE | MAP_FIXED | MAP_NORESERVE;
	struct lineage_batch_mmap req;
	struct lineage_batch_source *sources = NULL;
	struct lineage_batch_run *runs = NULL;
	struct file **files = NULL;
	struct mm_struct *mm = current->mm;
	struct vm_area_struct *vma;
	unsigned long base, size, end;
	u64 cursor = 0, started, lock_started, map_started;
	unsigned int i;
	int ret = 0;
	LIST_HEAD(uf);

	if (cmd != LINEAGE_BATCH_MMAP)
		return -ENOTTY;
	if (!mm || copy_from_user(&req, (void __user *)arg, sizeof(req)))
		return -EFAULT;
	if (req.version != LINEAGE_BATCH_MMAP_VERSION || req.flags ||
	    !req.nr_sources || req.nr_sources > LINEAGE_BATCH_MAX_SOURCES ||
	    !req.nr_runs || req.nr_runs > LINEAGE_BATCH_MAX_RUNS ||
	    !req.base || !req.length || !IS_ALIGNED(req.base, PAGE_SIZE) ||
	    !IS_ALIGNED(req.length, PAGE_SIZE) ||
	    req.base > ULONG_MAX || req.length > ULONG_MAX)
		return -EINVAL;
	base = req.base;
	size = req.length;
	if (check_add_overflow(base, size, &end) || end > TASK_SIZE ||
	    !access_ok((void __user *)base, size))
		return -EINVAL;
	/* The output header must survive replacement of the reservation. */
	if (arg > ULONG_MAX - sizeof(req) ||
	    (arg < end && arg + sizeof(req) > base))
		return -EINVAL;
	req.mapped_runs = req.validate_ns = req.lock_wait_ns = req.map_ns = 0;
	started = ktime_get_ns();
	sources = memdup_array_user(u64_to_user_ptr(req.sources), req.nr_sources,
				   sizeof(*sources));
	if (IS_ERR(sources))
		return PTR_ERR(sources);
	runs = vmemdup_array_user(u64_to_user_ptr(req.runs), req.nr_runs,
				 sizeof(*runs));
	if (IS_ERR(runs)) {
		ret = PTR_ERR(runs);
		runs = NULL;
		goto out;
	}
	files = kcalloc(req.nr_sources, sizeof(*files), GFP_KERNEL);
	if (!files) {
		ret = -ENOMEM;
		goto out;
	}
	for (i = 0; i < req.nr_sources; i++) {
		if (sources[i].reserved || sources[i].fd < 0) {
			ret = -EINVAL;
			goto out;
		}
		files[i] = fget(sources[i].fd);
		if (!files[i]) {
			ret = -EBADF;
			goto out;
		}
		if (!S_ISREG(file_inode(files[i])->i_mode) ||
		    !(files[i]->f_mode & FMODE_READ)) {
			ret = -EACCES;
			goto out;
		}
	}
	for (i = 0; i < req.nr_runs; i++) {
		struct lineage_batch_run *run = &runs[i];
		u64 file_end;

		if (run->reserved || run->source >= req.nr_sources ||
		    run->offset != cursor || !run->length ||
		    !IS_ALIGNED(run->length, PAGE_SIZE) ||
		    !IS_ALIGNED(run->file_offset, PAGE_SIZE) ||
		    run->length > req.length - cursor ||
		    check_add_overflow(run->file_offset, run->length, &file_end) ||
		    file_end > S64_MAX ||
		    file_end > i_size_read(file_inode(files[run->source]))) {
			ret = -EINVAL;
			goto out;
		}
		cursor += run->length;
		/* Preserve per-mapping LSM and fanotify permission hooks, including
		 * offsets for the latter. Neither belongs under mmap_lock.
		 */
		ret = security_mmap_file(files[run->source], prot, flags);
		if (ret)
			goto out;
		ret = fsnotify_mmap_perm(files[run->source], prot,
					run->file_offset, run->length);
		if (ret)
			goto out;
		cond_resched();
	}
	if (cursor != req.length) {
		ret = -EINVAL;
		goto out;
	}
	req.validate_ns = ktime_get_ns() - started;
	lock_started = ktime_get_ns();
	if (mmap_write_lock_killable(mm)) {
		ret = -EINTR;
		goto out;
	}
	map_started = ktime_get_ns();
	req.lock_wait_ns = map_started - lock_started;
	vma = find_vma(mm, base);
	/* Never replace unrelated file maps, locked/sealed RAM, or uffd ranges.
	 * A plain reservation may have merged with adjacent anonymous mappings.
	 */
	if (!vma || vma->vm_start > base || vma->vm_end < end ||
	    !vma_is_anonymous(vma) || vma->vm_ops || userfaultfd_armed(vma) ||
	    !(vma->vm_flags & VM_NORESERVE) ||
	    (vma->vm_flags & (VM_SHARED | VM_LOCKED | VM_SEALED | VM_HUGETLB)) ||
	    (mm->def_flags & VM_LOCKED)) {
		ret = -EINVAL;
		goto unlock;
	}
	/* Unmap the reservation once, rather than splitting its tail per run. */
	ret = do_munmap(mm, base, size, &uf);
	if (ret)
		goto unlock;
	for (i = 0; i < req.nr_runs; i++) {
		struct lineage_batch_run *run = &runs[i];
		unsigned long populate, address;

		if (fatal_signal_pending(current)) {
			ret = -EINTR;
			break;
		}
		address = do_mmap(files[run->source], base + run->offset,
				run->length, prot, flags, 0,
				run->file_offset >> PAGE_SHIFT, &populate, &uf);
		if (IS_ERR_VALUE(address)) {
			ret = (long)address;
			break;
		}
		req.mapped_runs++;
		/* No MAP_POPULATE and no inherited mlock: keep demand paging. */
		if (WARN_ON_ONCE(populate || address != base + run->offset)) {
			ret = -EINVAL;
			break;
		}
		cond_resched();
	}
	if (ret) {
		int cleanup = do_munmap(mm, base, size, &uf);

		if (cleanup)
			ret = cleanup;
	}
unlock:
	req.map_ns = ktime_get_ns() - map_started;
	mmap_write_unlock(mm);
	userfaultfd_unmap_complete(mm, &uf);
out:
	if (files) {
		for (i = 0; i < req.nr_sources; i++)
			if (files[i])
				fput(files[i]);
	}
	kfree(files);
	kvfree(runs);
	kfree(sources);
	if (copy_to_user((void __user *)arg, &req, sizeof(req)))
		return -EFAULT;
	return ret;
}

static const struct file_operations lineage_batch_fops = {
	.owner = THIS_MODULE,
	.unlocked_ioctl = lineage_batch_ioctl,
	.llseek = noop_llseek,
};

static struct miscdevice lineage_batch_device = {
	.minor = MISC_DYNAMIC_MINOR,
	.name = "lineage_batch_mmap",
	.fops = &lineage_batch_fops,
	.mode = 0600,
};

static int __init lineage_batch_init(void)
{
	BUILD_BUG_ON(sizeof(struct lineage_batch_mmap) != 80);
	BUILD_BUG_ON(sizeof(struct lineage_batch_run) != 32);
	return misc_register(&lineage_batch_device);
}
device_initcall(lineage_batch_init);
