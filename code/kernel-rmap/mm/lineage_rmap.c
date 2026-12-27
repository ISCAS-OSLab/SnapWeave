// SPDX-License-Identifier: GPL-2.0
/* Fixed-address mixed-file VMA reverse mappings. Experimental, opt-in. */
#include <linux/bitops.h>
#include <linux/err.h>
#include <linux/file.h>
#include <linux/fs.h>
#include <linux/hash.h>
#include <linux/hugetlb.h>
#include <linux/init.h>
#include <linux/interval_tree_generic.h>
#include <linux/lineage_rmap.h>
#include <linux/mm.h>
#include <linux/module.h>
#include <linux/rmap.h>
#include <linux/shmem_fs.h>
#include <linux/slab.h>

/* Each layout describes one complete RAM region, relative to the VMA base. */
struct lineage_rmap_layout;

struct lineage_rmap_entry {
	struct rb_node rb;
	pgoff_t subtree_last;
	pgoff_t first;
	pgoff_t last;
	struct file *file;
	struct lineage_rmap_layout *layout;
	unsigned long offset;
};

struct lineage_rmap_registration {
	struct list_head member;
	struct vm_area_struct *vma;
	struct lineage_rmap_layout *layout;
};

struct lineage_rmap_bucket {
	struct mutex lock;
	struct list_head layouts;
};

struct lineage_rmap_layout {
	struct list_head cached;
	unsigned long key;
	unsigned int count;
	struct lineage_rmap_entry *entries;
	struct rw_semaphore members_lock;
	struct list_head members;
};

#define LINEAGE_BUCKET_BITS 6
static struct lineage_rmap_bucket buckets[1 << LINEAGE_BUCKET_BITS];

static int __init lineage_init_buckets(void)
{
	unsigned int i;

	for (i = 0; i < ARRAY_SIZE(buckets); i++) {
		mutex_init(&buckets[i].lock);
		INIT_LIST_HEAD(&buckets[i].layouts);
	}
	return 0;
}
core_initcall(lineage_init_buckets);

static inline pgoff_t lineage_first(struct lineage_rmap_entry *entry)
{
	return entry->first;
}

static inline pgoff_t lineage_last(struct lineage_rmap_entry *entry)
{
	return entry->last;
}

INTERVAL_TREE_DEFINE(struct lineage_rmap_entry, rb, pgoff_t, subtree_last,
	lineage_first, lineage_last, static, lineage_tree)

/* Group a bounded window by address_space, even when sources alternate. */
#define LINEAGE_RMAP_BATCH_SIZE 32

static void lineage_publish_entries(struct lineage_rmap_entry *entries,
				    unsigned int count)
{
	while (count) {
		unsigned int nr = min(count, (unsigned int)LINEAGE_RMAP_BATCH_SIZE);
		unsigned long pending = GENMASK(nr - 1, 0);

		while (pending) {
			struct address_space *mapping = entries[__ffs(pending)].file->f_mapping;
			unsigned long group = 0;
			unsigned int i;

			/* Collect outside the lock. All file references are held. */
			for_each_set_bit(i, &pending, nr) {
				if (entries[i].file->f_mapping == mapping)
					__set_bit(i, &group);
			}
			pending &= ~group;

			i_mmap_lock_write(mapping);
			for_each_set_bit(i, &group, nr) {
				lineage_tree_insert(&entries[i], &mapping->i_lineage_mmap);
			}
			i_mmap_unlock_write(mapping);
		}
		entries += nr;
		count -= nr;
		cond_resched();
	}
}

/* A hash selects candidates only. Validate every caller's descriptors and
 * geometry, then compare the entire ordered routing before sharing a layout.
 */
static int lineage_layout_key(struct vm_area_struct *vma,
		const struct lineage_rmap_run *runs, unsigned int count,
		unsigned long *key)
{
	unsigned long next = vma->vm_start, hash = count;
	unsigned int i;

	for (i = 0; i < count; i++) {
		const struct lineage_rmap_run *run = &runs[i];
		unsigned long bytes;

		if (!run->file || !S_ISREG(file_inode(run->file)->i_mode) ||
		    is_file_hugepages(run->file) || shmem_file(run->file) ||
		    IS_DAX(file_inode(run->file)) ||
		    !(run->file->f_mode & FMODE_READ) ||
		    (run->file->f_mode & FMODE_WRITE) || !run->pages ||
		    run->pages > (ULONG_MAX >> PAGE_SHIFT) ||
		    run->pgoff > ULONG_MAX - (run->pages - 1))
			return -EINVAL;
		bytes = run->pages << PAGE_SHIFT;
		if (!PAGE_ALIGNED(run->address) || run->address != next ||
		    run->address >= vma->vm_end || bytes > vma->vm_end - run->address)
			return -EINVAL;
		hash = (hash ^ (unsigned long)run->file->f_mapping) * GOLDEN_RATIO_PRIME;
		hash = (hash ^ run->pgoff) * GOLDEN_RATIO_PRIME;
		hash = (hash ^ run->pages) * GOLDEN_RATIO_PRIME;
		next += bytes;
		cond_resched();
	}
	if (next != vma->vm_end)
		return -EINVAL;
	*key = hash;
	return 0;
}

static bool lineage_layout_matches(const struct lineage_rmap_layout *layout,
		const struct lineage_rmap_run *runs, unsigned int count)
{
	unsigned int i;

	if (layout->count != count)
		return false;
	for (i = 0; i < count; i++) {
		const struct lineage_rmap_entry *entry = &layout->entries[i];

		if (entry->file->f_mapping != runs[i].file->f_mapping ||
		    file_inode(entry->file) != file_inode(runs[i].file) ||
		    entry->first != runs[i].pgoff ||
		    entry->last - entry->first + 1 != runs[i].pages)
			return false;
	}
	return true;
}

static void lineage_free_layout(struct lineage_rmap_layout *layout, bool published)
{
	unsigned int i;

	for (i = 0; i < layout->count; i++) {
		struct lineage_rmap_entry *entry = &layout->entries[i];
		struct address_space *mapping = entry->file->f_mapping;

		if (published) {
			i_mmap_lock_write(mapping);
			lineage_tree_remove(entry, &mapping->i_lineage_mmap);
			i_mmap_unlock_write(mapping);
		}
		allow_write_access(entry->file);
		fput(entry->file);
		cond_resched();
	}
	kvfree(layout->entries);
	kfree(layout);
}

static struct lineage_rmap_layout *lineage_create_layout(
		const struct lineage_rmap_run *runs, unsigned int count,
		unsigned long key)
{
	struct lineage_rmap_layout *layout;
	unsigned int i;
	int error;

	layout = kzalloc(sizeof(*layout), GFP_KERNEL);
	if (!layout)
		return ERR_PTR(-ENOMEM);
	layout->entries = kvcalloc(count, sizeof(*layout->entries), GFP_KERNEL);
	if (!layout->entries) {
		kfree(layout);
		return ERR_PTR(-ENOMEM);
	}
	layout->key = key;
	init_rwsem(&layout->members_lock);
	INIT_LIST_HEAD(&layout->members);
	for (i = 0; i < count; i++) {
		const struct lineage_rmap_run *run = &runs[i];
		struct lineage_rmap_entry *entry = &layout->entries[i];
		u64 size, offset, bytes = (u64)run->pages << PAGE_SHIFT;

		error = deny_write_access(run->file);
		if (error)
			goto invalid;
		entry->file = get_file(run->file);
		layout->count++;
		size = i_size_read(file_inode(run->file));
		offset = (u64)run->pgoff << PAGE_SHIFT;
		if ((u64)run->pgoff > ((u64)LLONG_MAX >> PAGE_SHIFT) ||
		    offset > size || bytes > size - offset) {
			error = -EINVAL;
			goto invalid;
		}
		entry->first = run->pgoff;
		entry->last = run->pgoff + run->pages - 1;
		entry->offset = run->address - runs[0].address;
		entry->layout = layout;
	}
	lineage_publish_entries(layout->entries, count);
	return layout;
invalid:
	lineage_free_layout(layout, false);
	return ERR_PTR(error);
}

static bool lineage_valid_vma(struct vm_area_struct *vma)
{
	/* Ordinary file VMAs already participate in i_mmap: registering them
	 * here as well would visit and account the same PTE twice. */
	return !(!vma->vm_file || !S_ISCHR(file_inode(vma->vm_file)->i_mode) ||
	    !vma->vm_ops || !vma->vm_ops->file_rmap_unlink ||
	    !vma->vm_ops->file_rmap_offset || !vma->vm_ops->may_split ||
	    !vma->vm_ops->file_rmap_mappings ||
	    !vma->vm_ops->mprotect || !(vma->vm_flags & VM_DONTCOPY) ||
	    !(vma->vm_flags & VM_DONTEXPAND) || (vma->vm_flags & VM_SHARED));
}

static void lineage_attach_vma(struct lineage_rmap_layout *layout,
		struct lineage_rmap_registration *registration, struct vm_area_struct *vma)
{
	registration->vma = vma;
	registration->layout = layout;
	down_write(&layout->members_lock);
	list_add_tail(&registration->member, &layout->members);
	up_write(&layout->members_lock);
}

struct lineage_rmap_registration *lineage_rmap_register(
	struct vm_area_struct *vma, const struct lineage_rmap_run *runs,
	unsigned int count)
{
	struct lineage_rmap_registration *registration;
	struct lineage_rmap_layout *layout;
	struct lineage_rmap_bucket *bucket;
	unsigned long key;
	int error;

	if (!count || !lineage_valid_vma(vma))
		return ERR_PTR(-EINVAL);
	error = lineage_layout_key(vma, runs, count, &key);
	if (error)
		return ERR_PTR(error);
	registration = kmalloc(sizeof(*registration), GFP_KERNEL);
	if (!registration)
		return ERR_PTR(-ENOMEM);
	bucket = &buckets[hash_long(key, LINEAGE_BUCKET_BITS)];
	mutex_lock(&bucket->lock);
	list_for_each_entry(layout, &bucket->layouts, cached) {
		if (layout->key == key && lineage_layout_matches(layout, runs, count))
			goto attach;
	}
	layout = lineage_create_layout(runs, count, key);
	if (IS_ERR(layout)) {
		mutex_unlock(&bucket->lock);
		kfree(registration);
		return ERR_CAST(layout);
	}
	list_add(&layout->cached, &bucket->layouts);
attach:
	lineage_attach_vma(layout, registration, vma);
	mutex_unlock(&bucket->lock);
	return registration;
}
EXPORT_SYMBOL_GPL(lineage_rmap_register);

struct lineage_rmap_registration *lineage_rmap_reuse(
	struct vm_area_struct *vma, const struct lineage_rmap_registration *peer)
{
	struct lineage_rmap_registration *registration;

	if (!lineage_valid_vma(vma) ||
	    vma->vm_end - vma->vm_start != peer->vma->vm_end - peer->vma->vm_start)
		return ERR_PTR(-EINVAL);
	registration = kmalloc(sizeof(*registration), GFP_KERNEL);
	if (!registration)
		return ERR_PTR(-ENOMEM);
	lineage_attach_vma(peer->layout, registration, vma);
	return registration;
}
EXPORT_SYMBOL_GPL(lineage_rmap_reuse);

void lineage_rmap_unregister(struct lineage_rmap_registration *registration)
{
	struct lineage_rmap_layout *layout;
	struct lineage_rmap_bucket *bucket;
	bool last;

	if (!registration)
		return;
	layout = registration->layout;
	bucket = &buckets[hash_long(layout->key, LINEAGE_BUCKET_BITS)];
	mutex_lock(&bucket->lock);
	down_write(&layout->members_lock);
	list_del(&registration->member);
	last = list_empty(&layout->members);
	up_write(&layout->members_lock);
	if (last)
		list_del(&layout->cached);
	mutex_unlock(&bucket->lock);
	kfree(registration);
	/* No member or registry lookup can now reuse the retired layout.
	 * Removing each node under its mapping lock drains existing walkers.
	 */
	if (last)
		lineage_free_layout(layout, true);
}
EXPORT_SYMBOL_GPL(lineage_rmap_unregister);

bool lineage_rmap_walk(struct address_space *mapping, pgoff_t first,
	pgoff_t last, struct folio *folio, struct rmap_walk_control *rwc)
{
	struct lineage_rmap_entry *entry;

	lockdep_assert_held(&mapping->i_mmap_rwsem);
	for (entry = lineage_tree_iter_first(&mapping->i_lineage_mmap, first, last);
	     entry; entry = lineage_tree_iter_next(entry, first, last)) {
		struct lineage_rmap_layout *layout = entry->layout;
		struct lineage_rmap_registration *reg;
		unsigned long offset = entry->offset +
			((max(first, entry->first) - entry->first) << PAGE_SHIFT);
		bool more = true;

		if (rwc->try_lock) {
			if (!down_read_trylock(&layout->members_lock)) {
				rwc->contended = true;
				return false;
			}
		} else {
			down_read(&layout->members_lock);
		}
		list_for_each_entry(reg, &layout->members, member) {
			struct vm_area_struct *vma = reg->vma;
			unsigned long address = vma->vm_start + offset;

			cond_resched();
			if (rwc->invalid_vma && rwc->invalid_vma(vma, rwc->arg))
				continue;
			if (!rwc->rmap_one(folio, vma, address, rwc->arg) ||
			    (rwc->done && rwc->done(folio))) {
				more = false;
				break;
			}
		}
		up_read(&layout->members_lock);
		if (!more)
			return false;
	}
	return true;
}
