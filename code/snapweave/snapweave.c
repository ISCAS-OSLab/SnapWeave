// SPDX-License-Identifier: GPL-2.0
/*
 * snapweave.c
 *
 * An experimental mixed-source, MAP_PRIVATE VMA for a microVM's contiguous
 * host virtual Guest-RAM range.  It is intentionally narrow: manifest setup
 * is immutable before mmap(), sources are regular read-only files, and the
 * hot fault path only performs an extent lookup before delegating to the
 * kernel's exported filemap_fault().
 *
 * This is a research prototype, not a general-purpose driver.  In
 * particular, it has no persistent on-disk index: Cube will materialize the
 * active snapshot's sparse default-plus-overlay manifest before configuring
 * this object.  The important property being tested is page identity: a fault
 * for a B0 extent
 * returns B0's page-cache folio, rather than copied bytes in a new anonymous
 * page.
 */
#define pr_fmt(fmt) KBUILD_MODNAME ": " fmt

#include <linux/cdev.h>
#include <linux/cred.h>
#include <linux/file.h>
#include <linux/fs.h>
#include <linux/kernel.h>
#include <linux/kref.h>
#include <linux/ktime.h>
#include <linux/mm.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/pagemap.h>
#include <linux/slab.h>
#include <linux/uaccess.h>
#include <linux/vmalloc.h>

#include "snapweave_uapi.h"
#include "lineage_ra_window.h"
#include "lineage_lookup.h"

#if defined(CONFIG_LINEAGE_FILE_RMAP) && __has_include(<linux/lineage_rmap.h>)
#include <linux/lineage_rmap.h>
#define LINEAGE_HAVE_FILE_RMAP 1
#endif

#if __has_include(<linux/lineage_readahead.h>)
#include <linux/lineage_readahead.h>
#define LINEAGE_HAVE_NATIVE_READAHEAD 1
#endif

struct lineage_source {
	struct file *file;
};

struct lineage_disk_key_v2 {
	__le32 start_page, pages, source_page, source_id, rank;
};
static_assert(sizeof(struct lineage_disk_key_v2) == 20);


struct lineage_ctx {
	struct kref refs;
	/* Serializes ioctl transactions including user copies, but is never
	 * acquired by mmap/fault/rmap. The inner lock protects mmap-visible state.
	 * Lock order: ioctl_lock -> (user fault / mmap_lock) -> lock.
	 */
	struct mutex ioctl_lock;
	struct mutex lock;
	u64 size;
	u32 nr_sources;
	u32 nr_extents;
	u32 extent_capacity;
	u32 default_source;
	u64 default_source_offset;
	bool sealed;
	bool has_default;
	struct lineage_source sources[LINEAGE_RAM_MAX_SOURCES];
	struct lineage_extent *extents;
	struct lineage_disk_key_v2 *packed_keys;
	struct lineage_lookup_node *lookup_tree;
	u32 lookup_tree_nodes;
	bool use_lookup_tree;
	bool prebuilt_index;
	/* Only the small per-open shell points to a shared sealed context. */
	struct lineage_ctx *shared_layout;
#if defined(LINEAGE_FILE_RMAP_API) && LINEAGE_FILE_RMAP_API >= 2
	/* Protected by lock. Members all use this exact sealed context. */
	struct list_head rmap_members;
#endif
	struct list_head cache_link;
	struct file *index_file;
	u64 index_bytes;
	loff_t source_sizes[LINEAGE_RAM_MAX_SOURCES];
	kuid_t cache_fsuid;
	kgid_t cache_fsgid;
};

/* Bound persistent references, not active VMs. Eviction never invalidates a
 * mapped layout. Miss construction is serialized so a burst builds only once.
 */
#define LINEAGE_LAYOUT_CACHE_ENTRIES 16
#define LINEAGE_LAYOUT_CACHE_BYTES (64ULL << 20)
static LIST_HEAD(lineage_layout_cache);
static DEFINE_MUTEX(lineage_layout_cache_lock);
static u32 lineage_layout_cache_count;
static u64 lineage_layout_cache_bytes;
static atomic64_t layout_cache_hits = ATOMIC64_INIT(0);
static atomic64_t layout_cache_misses = ATOMIC64_INIT(0);
static atomic64_t layout_cache_evictions = ATOMIC64_INIT(0);

struct lineage_mapping {
	struct file *source;
	u64 source_byte_offset;
	u64 run_start;
	u64 run_end;
};

struct lineage_vma_state {
	struct kref refs;
	struct lineage_ctx *ctx;
#ifdef LINEAGE_HAVE_FILE_RMAP
	struct lineage_rmap_registration *registration;
#if defined(LINEAGE_FILE_RMAP_API) && LINEAGE_FILE_RMAP_API >= 2
	struct list_head rmap_member;
#endif
#endif
};

static dev_t lineage_dev;
static struct cdev lineage_cdev;
static struct class *lineage_class;
static bool disable_readahead;
static bool enable_map_pages = true;
static bool enable_run_readahead;
#ifdef LINEAGE_HAVE_NATIVE_READAHEAD
static bool enable_native_run_readahead = true;
#else
static bool enable_native_run_readahead;
#endif
static bool lookup_btree = true;
static bool profile_forward_lookup;
#define LINEAGE_PROFILE_COUNTERS(X) \
	X(profile_lookup_calls) X(profile_lookup_ns) \
	X(profile_clock_samples) X(profile_clock_ns) \
	X(profile_load_calls) X(profile_load_ns) X(profile_load_failures) \
	X(profile_validate_calls) X(profile_validate_ns)
#define LINEAGE_PROFILE_DECLARE(name) static atomic64_t name = ATOMIC64_INIT(0);
LINEAGE_PROFILE_COUNTERS(LINEAGE_PROFILE_DECLARE)
#undef LINEAGE_PROFILE_DECLARE
static atomic64_t lookup_array_seals = ATOMIC64_INIT(0);
static atomic64_t lookup_tree_seals = ATOMIC64_INIT(0);
static atomic64_t lookup_prebuilt_seals = ATOMIC64_INIT(0);
#ifdef LINEAGE_HAVE_NATIVE_READAHEAD
static bool native_run_readahead_available = true;
#else
static bool native_run_readahead_available;
#endif
static atomic64_t native_ra_fault_calls = ATOMIC64_INIT(0);
static atomic64_t run_ra_requests = ATOMIC64_INIT(0);
static atomic64_t run_ra_requested_pages = ATOMIC64_INIT(0);
static atomic64_t run_ra_clipped_requests = ATOMIC64_INIT(0);
static bool enable_file_rmap = true;
#ifdef LINEAGE_HAVE_FILE_RMAP
static bool file_rmap_available = true;
#else
static bool file_rmap_available;
#endif
static atomic64_t map_pages_calls = ATOMIC64_INIT(0);
static atomic64_t map_pages_candidate_pages = ATOMIC64_INIT(0);
static atomic64_t rmap_large_folio_faults = ATOMIC64_INIT(0);

static int lineage_set_lookup_btree(const char *value,
				    const struct kernel_param *kp)
{
	bool enabled;
	int ret = kstrtobool(value, &enabled);
	if (ret)
		return ret;
	if (THIS_MODULE->state == MODULE_STATE_LIVE &&
	    enabled != READ_ONCE(lookup_btree) && module_refcount(THIS_MODULE) > 0)
		return -EBUSY;
	return param_set_bool(value, kp);
}
static const struct kernel_param_ops lineage_lookup_ops = {
	.set = lineage_set_lookup_btree,
	.get = param_get_bool,
};
static int lineage_set_profile(const char *value, const struct kernel_param *kp)
{
	if (THIS_MODULE->state == MODULE_STATE_LIVE && module_refcount(THIS_MODULE) > 0)
		return -EBUSY;
	return param_set_bool(value, kp);
}
static const struct kernel_param_ops lineage_profile_ops = {
	.set = lineage_set_profile,
	.get = param_get_bool,
};
module_param_cb(profile_forward_lookup, &lineage_profile_ops, &profile_forward_lookup, 0644);
MODULE_PARM_DESC(profile_forward_lookup,
	"diagnostic timing only; includes clock/interrupt overhead; change at refcnt=0");
module_param_cb(lookup_btree, &lineage_lookup_ops, &lookup_btree, 0644);
MODULE_PARM_DESC(lookup_btree,
	"static four-way forward lookup; default tree; change only at refcnt=0");

module_param(disable_readahead, bool, 0644);
MODULE_PARM_DESC(disable_readahead,
	"mark temporary source VMAs VM_RAND_READ to suppress filemap mmap readahead");
module_param(enable_map_pages, bool, 0644);
MODULE_PARM_DESC(enable_map_pages,
	"map already-cached source folios around a fault, clipped at manifest boundaries");
static int lineage_set_legacy_readahead(const char *value,
				       const struct kernel_param *kp)
{
	bool enabled;
	int ret = kstrtobool(value, &enabled);

	if (ret)
		return ret;
	if (enabled && READ_ONCE(enable_native_run_readahead))
		return -EINVAL;
	if (THIS_MODULE->state == MODULE_STATE_LIVE &&
	    enabled != READ_ONCE(enable_run_readahead) &&
	    module_refcount(THIS_MODULE) > 0)
		return -EBUSY;
	return param_set_bool(value, kp);
}
static const struct kernel_param_ops lineage_legacy_readahead_ops = {
	.set = lineage_set_legacy_readahead,
	.get = param_get_bool,
};
module_param_cb(enable_run_readahead, &lineage_legacy_readahead_ops,
		&enable_run_readahead, 0644);
MODULE_PARM_DESC(enable_run_readahead,
	"experimental miss-only source read-around clipped to a manifest run; disable_readahead overrides; change only at refcnt=0");

static int lineage_set_native_readahead(const char *value,
				       const struct kernel_param *kp)
{
	bool enabled;
	int ret = kstrtobool(value, &enabled);

	if (ret)
		return ret;
	if (enabled && !native_run_readahead_available)
		return -EOPNOTSUPP;
	if (enabled && READ_ONCE(enable_run_readahead))
		return -EINVAL;
	if (THIS_MODULE->state == MODULE_STATE_LIVE &&
	    enabled != READ_ONCE(enable_native_run_readahead) &&
	    module_refcount(THIS_MODULE) > 0)
		return -EBUSY;
	return param_set_bool(value, kp);
}

static const struct kernel_param_ops lineage_native_readahead_ops = {
	.set = lineage_set_native_readahead,
	.get = param_get_bool,
};
module_param_cb(enable_native_run_readahead, &lineage_native_readahead_ops,
		&enable_native_run_readahead, 0644);
MODULE_PARM_DESC(enable_native_run_readahead,
	"native mmap readahead with request-local manifest bounds; requires patched Host; change only at refcnt=0");
module_param(enable_file_rmap, bool, 0444);
MODULE_PARM_DESC(enable_file_rmap,
	"experimental Host-kernel reverse index; fixed-address unsplittable VMAs only");
static const struct kernel_param_ops lineage_readonly_bool_ops = {
	.get = param_get_bool,
};
module_param_cb(file_rmap_available, &lineage_readonly_bool_ops,
		&file_rmap_available, 0444);
MODULE_PARM_DESC(file_rmap_available,
	"module was built against CONFIG_LINEAGE_FILE_RMAP Host kernel ABI");

static int lineage_param_get_atomic64(char *buffer,
				      const struct kernel_param *kp)
{
	return sysfs_emit(buffer, "%lld\n",
			  (long long)atomic64_read(kp->arg));
}

static const struct kernel_param_ops lineage_param_ops_atomic64 = {
	.get = lineage_param_get_atomic64,
};
module_param_cb(layout_cache_hits, &lineage_param_ops_atomic64, &layout_cache_hits, 0444);
module_param_cb(layout_cache_misses, &lineage_param_ops_atomic64, &layout_cache_misses, 0444);
module_param_cb(layout_cache_evictions, &lineage_param_ops_atomic64, &layout_cache_evictions, 0444);
#define LINEAGE_PROFILE_EXPORT(name) \
	module_param_cb(name, &lineage_param_ops_atomic64, &name, 0444);
LINEAGE_PROFILE_COUNTERS(LINEAGE_PROFILE_EXPORT)
#undef LINEAGE_PROFILE_EXPORT

module_param_cb(lookup_array_seals, &lineage_param_ops_atomic64,
		&lookup_array_seals, 0444);
module_param_cb(lookup_tree_seals, &lineage_param_ops_atomic64,
		&lookup_tree_seals, 0444);
module_param_cb(lookup_prebuilt_seals, &lineage_param_ops_atomic64,
		&lookup_prebuilt_seals, 0444);
MODULE_PARM_DESC(lookup_array_seals, "successfully sealed array contexts (not fault calls)");
MODULE_PARM_DESC(lookup_tree_seals, "successfully sealed tree contexts (not fault calls)");

module_param_cb(run_ra_requests, &lineage_param_ops_atomic64,
		&run_ra_requests, 0444);
module_param_cb(run_ra_requested_pages, &lineage_param_ops_atomic64,
		&run_ra_requested_pages, 0444);
module_param_cb(run_ra_clipped_requests, &lineage_param_ops_atomic64,
		&run_ra_clipped_requests, 0444);
module_param_cb(native_ra_fault_calls, &lineage_param_ops_atomic64,
		&native_ra_fault_calls, 0444);
module_param_cb(native_run_readahead_available, &lineage_readonly_bool_ops,
		&native_run_readahead_available, 0444);

module_param_cb(map_pages_calls, &lineage_param_ops_atomic64,
		&map_pages_calls, 0444);
MODULE_PARM_DESC(map_pages_calls,
	"number of lineage-aware fault-around callbacks");
module_param_cb(map_pages_candidate_pages, &lineage_param_ops_atomic64,
		&map_pages_candidate_pages, 0444);
MODULE_PARM_DESC(map_pages_candidate_pages,
	"pages offered to filemap_map_pages after manifest-boundary clipping");
module_param_cb(rmap_large_folio_faults, &lineage_param_ops_atomic64,
		&rmap_large_folio_faults, 0444);
MODULE_PARM_DESC(rmap_large_folio_faults,
	"large source folios returned by fault while experimental file rmap is enabled");

static bool lineage_page_aligned(u64 value)
{
	return !(value & (PAGE_SIZE - 1));
}

static void lineage_ctx_put(struct lineage_ctx *ctx);

static void lineage_ctx_release(struct kref *refs)
{
	struct lineage_ctx *ctx = container_of(refs, struct lineage_ctx, refs);
	u32 i;

	if (ctx->shared_layout)
		lineage_ctx_put(ctx->shared_layout);
	if (ctx->index_file) {
		mapping_allow_writable(ctx->index_file->f_mapping);
		allow_write_access(ctx->index_file);
		fput(ctx->index_file);
	}
	for (i = 0; i < ctx->nr_sources; i++) {
		if (ctx->sources[i].file)
			fput(ctx->sources[i].file);
	}
	kvfree(ctx->packed_keys);
	kvfree(ctx->extents);
	kvfree(ctx->lookup_tree);
	kfree(ctx);
}

static void lineage_ctx_get(struct lineage_ctx *ctx)
{
	kref_get(&ctx->refs);
}

static void lineage_ctx_put(struct lineage_ctx *ctx)
{
	kref_put(&ctx->refs, lineage_ctx_release);
}

static struct lineage_ctx *lineage_vma_ctx(struct vm_area_struct *vma)
{
	struct lineage_vma_state *state = vma->vm_private_data;

	return state->ctx;
}

#ifdef LINEAGE_HAVE_FILE_RMAP
static void lineage_unregister_file_rmap(struct lineage_vma_state *state)
{
	if (!state->registration)
		return;
#if defined(LINEAGE_FILE_RMAP_API) && LINEAGE_FILE_RMAP_API >= 2
	mutex_lock(&state->ctx->lock);
	list_del(&state->rmap_member);
#endif
	lineage_rmap_unregister(state->registration);
	state->registration = NULL;
#if defined(LINEAGE_FILE_RMAP_API) && LINEAGE_FILE_RMAP_API >= 2
	mutex_unlock(&state->ctx->lock);
#endif
}
#endif

static void lineage_vma_state_release(struct kref *refs)
{
	struct lineage_vma_state *state = container_of(refs, struct lineage_vma_state, refs);

#ifdef LINEAGE_HAVE_FILE_RMAP
	/* Also covers mmap failure before the normal pre-page-table-free hook. */
	lineage_unregister_file_rmap(state);
#endif
	lineage_ctx_put(state->ctx);
	kfree(state);
}

static int lineage_open(struct inode *inode, struct file *file)
{
	struct lineage_ctx *ctx;

	ctx = kzalloc(sizeof(*ctx), GFP_KERNEL);
	if (!ctx)
		return -ENOMEM;

	kref_init(&ctx->refs);
	mutex_init(&ctx->ioctl_lock);
	mutex_init(&ctx->lock);
#if defined(LINEAGE_FILE_RMAP_API) && LINEAGE_FILE_RMAP_API >= 2
	INIT_LIST_HEAD(&ctx->rmap_members);
#endif
	file->private_data = ctx;
	pr_info("open: pid=%d comm=%s ctx=%px file=%px\n",
		current->pid, current->comm, ctx, file);
	return 0;
}

static int lineage_release(struct inode *inode, struct file *file)
{
	struct lineage_ctx *ctx = file->private_data;

	pr_info("release: pid=%d comm=%s ctx=%px file=%px size=%llu sources=%u extents=%u sealed=%d\n",
		current->pid, current->comm, ctx, file,
		ctx ? ctx->size : 0, ctx ? ctx->nr_sources : 0,
		ctx ? ctx->nr_extents : 0, ctx ? ctx->sealed : 0);
	if (ctx)
		lineage_ctx_put(ctx);
	return 0;
}

/* All arithmetic after reading a 4 KiB page field uses 64 bits. Keep
 * the immutable disk keys packed even while multiple VMAs share them. */
static struct lineage_extent lineage_unpack_key(const struct lineage_disk_key_v2 *key)
{
	u64 first = le32_to_cpu(key->start_page);

	return (struct lineage_extent) {
		.start = first << 12,
		.end = (first + le32_to_cpu(key->pages)) << 12,
		.source_offset = (u64)le32_to_cpu(key->source_page) << 12,
		.source_id = le32_to_cpu(key->source_id),
		.sorted_index = le32_to_cpu(key->rank),
	};
}

static struct lineage_lookup_result lineage_lookup_packed(const struct lineage_ctx *ctx,
		u64 offset, struct lineage_extent *hit)
{
	struct lineage_lookup_result result = { .run_end = U64_MAX };
	u32 node = 0, low = 0, high = ctx->nr_extents;

	while (ctx->use_lookup_tree ? node < ctx->lookup_tree_nodes : low < high) {
		u32 mid = low + (high - low) / 2;
		u32 slots = ctx->use_lookup_tree ? LINEAGE_TREE_KEYS : 1;
		u32 base = ctx->use_lookup_tree ? node * LINEAGE_TREE_KEYS : mid;
		u32 k;

		for (k = 0; k < slots; k++) {
			struct lineage_extent key = lineage_unpack_key(&ctx->packed_keys[base + k]);
			if (key.sorted_index == ctx->nr_extents)
				break;
			if (offset < key.start) {
				result.run_end = key.start;
				if (!ctx->use_lookup_tree)
					high = mid;
				break;
			}
			if (offset < key.end) {
				*hit = key;
				return (struct lineage_lookup_result){hit, key.sorted_index,
					key.start, key.end};
			}
			result.run_start = key.end;
			if (!ctx->use_lookup_tree)
				low = mid + 1;
		}
		node = node * LINEAGE_TREE_FANOUT + 1 + k;
	}
	return result;
}

static __always_inline int lineage_resolve_index(const struct lineage_ctx *ctx,
						u64 offset, struct lineage_mapping *mapping)
{
	struct lineage_lookup_result result;
	struct lineage_extent hit;

	if (ctx->packed_keys)
		result = lineage_lookup_packed(ctx, offset, &hit);
	else if (ctx->use_lookup_tree)
		result = lineage_lookup_tree(ctx->lookup_tree, ctx->lookup_tree_nodes,
					     ctx->nr_extents, offset);
	else
		result = lineage_lookup_array(ctx->extents, ctx->nr_extents, offset);
	if (result.extent) {
		const struct lineage_extent *extent = result.extent;

		if (extent->source_id >= ctx->nr_sources ||
		    !ctx->sources[extent->source_id].file)
			return -EINVAL;
		mapping->source = ctx->sources[extent->source_id].file;
		mapping->source_byte_offset = extent->source_offset +
			(offset - extent->start);
		mapping->run_start = extent->start;
		mapping->run_end = extent->end;
		return 0;
	}

	if (!ctx->has_default || ctx->default_source >= ctx->nr_sources ||
	    !ctx->sources[ctx->default_source].file)
		return -EINVAL;

	/* Both layouts supply predecessor/successor boundaries without consulting
	 * the other representation. A tree context no longer owns an array. */
	mapping->source = ctx->sources[ctx->default_source].file;
	mapping->source_byte_offset = ctx->default_source_offset + offset;
	mapping->run_start = result.run_start;
	mapping->run_end = min_t(u64, result.run_end, ctx->size);
	return 0;
}

static int lineage_resolve(const struct lineage_ctx *ctx, u64 offset,
			   struct lineage_mapping *mapping)
{
	u64 started, elapsed, calls;
	int ret;
	if (likely(!READ_ONCE(profile_forward_lookup)))
		return lineage_resolve_index(ctx, offset, mapping);
	/* The resolver does not sleep. Keep clocks on one CPU; IRQ time remains.
	 * Aggregation occurs outside the timed section. Never use this diagnostic
	 * run for application latency or memory comparisons. */
	preempt_disable();
	started = ktime_get_ns();
	ret = lineage_resolve_index(ctx, offset, mapping);
	elapsed = ktime_get_ns() - started;
	preempt_enable();
	atomic64_add(elapsed, &profile_lookup_ns);
	calls = atomic64_inc_return(&profile_lookup_calls);
	if (!(calls & 1023)) {
		preempt_disable();
		started = ktime_get_ns();
		elapsed = ktime_get_ns() - started;
		preempt_enable();
		atomic64_add(elapsed, &profile_clock_ns);
		atomic64_inc(&profile_clock_samples);
	}
	return ret;
}

/*
 * Use a temporary VMA only for the filemap helper.  filemap_fault() consumes
 * vm_file and vmf->pgoff to find the source inode/page cache, then returns a
 * locked source page in vmf->page.  The generic private-fault completion
 * path maps that page at the original SnapWeave VMA address, preserving the
 * normal MAP_PRIVATE CoW semantics for a later write.
 */
static void lineage_run_readahead(const struct lineage_mapping *mapping,
				 u64 object_offset)
{
	struct file *file = mapping->source;
	struct address_space *cache = file->f_mapping;
	struct file_ra_state ra = { 0 };
	pgoff_t index = mapping->source_byte_offset >> PAGE_SHIFT;
	u64 run_byte_start = mapping->source_byte_offset -
		(object_offset - mapping->run_start);
	unsigned long run_start = run_byte_start >> PAGE_SHIFT;
	unsigned long run_end = run_start +
		((mapping->run_end - mapping->run_start) >> PAGE_SHIFT);
	unsigned long file_pages = DIV_ROUND_UP_ULL(i_size_read(cache->host), PAGE_SIZE);
	unsigned long pages = READ_ONCE(file->f_ra.ra_pages);
	struct lineage_ra_window window;
	struct folio *folio;

	/* Immutable regular sources and base-page minimum allocation only. No
	 * mapping-wide folio policy changes: other users may share this inode. */
	if (!pages || mapping_min_folio_order(cache))
		return;
	folio = filemap_get_folio(cache, index);
	if (!IS_ERR(folio)) {
		folio_put(folio);
		return;
	}
	window = lineage_clip_ra(index, run_start, run_end, file_pages, pages);
	if (!window.count)
		return;
	{
		DEFINE_READAHEAD(ractl, file, &ra, cache, window.start);

		ra.ra_pages = pages;
		atomic64_inc(&run_ra_requests);
		atomic64_add(window.count, &run_ra_requested_pages);
		if (window.count < pages || window.start !=
		    (index > pages / 2 ? index - pages / 2 : 0))
			atomic64_inc(&run_ra_clipped_requests);
		/* Exported primitive does not itself clip at EOF or a run. Both
		 * are handled above. lookahead=0 avoids async continuation markers;
		 * generic mmap readahead is also disabled in the synthetic VMA.
		 * This is a fixed-window prototype, NOT normal adaptive readahead.
		 * Counts are candidate pages, not newly inserted pages or I/O. */
		filemap_invalidate_lock_shared(cache);
		page_cache_ra_unbounded(&ractl, window.count, 0);
		filemap_invalidate_unlock_shared(cache);
	}
}

static vm_fault_t lineage_fault(struct vm_fault *vmf)
{
	struct lineage_ctx *ctx = lineage_vma_ctx(vmf->vma);
	struct lineage_mapping mapping;
	struct vm_area_struct source_vma;
	struct vm_fault source_vmf;
	vm_flags_t source_vm_flags;
	vm_fault_t ret;
	u64 offset;
	u64 source_byte_offset;
	bool run_readahead = READ_ONCE(enable_run_readahead);
	bool no_readahead = READ_ONCE(disable_readahead);

	/* vm_pgoff advances when mprotect/munmap splits a VMA. vmf->pgoff
	 * retains the logical object page index; address - vm_start does not. */
	if ((u64)vmf->pgoff >= (ctx->size >> PAGE_SHIFT))
		return VM_FAULT_SIGBUS;
	offset = (u64)vmf->pgoff << PAGE_SHIFT;
	if (offset >= ctx->size)
		return VM_FAULT_SIGBUS;

	/* The manifest is sealed before mmap(), so this lookup is lock-free. */
	if (lineage_resolve(ctx, offset, &mapping))
		return VM_FAULT_SIGBUS;
	source_byte_offset = mapping.source_byte_offset;
	if (!lineage_page_aligned(source_byte_offset))
		return VM_FAULT_SIGBUS;

	/* Do not mutate the live VMA: concurrent vCPU faults may select sources
	 * from different generations at the same time. */
	/* vm_area_struct and vm_fault intentionally expose several immutable
	 * members on current kernels.  This is a private, stack-only view passed
	 * to filemap_fault(), never a mutation of the live VMA.  memcpy keeps the
	 * kernel's immutable-member discipline for live VMAs intact. */
	memcpy(&source_vma, vmf->vma, sizeof(source_vma));
	memcpy((char *)&source_vma + offsetof(struct vm_area_struct, vm_file),
	       &mapping.source, sizeof(mapping.source));
	memcpy((char *)&source_vma + offsetof(struct vm_area_struct, vm_pgoff),
	       &(pgoff_t){ source_byte_offset >> PAGE_SHIFT }, sizeof(pgoff_t));
	/* filemap_fault() normally applies mmap read-around/readahead.  Guest-RAM
	 * faults need not be sequential in source-file offset, especially where
	 * the lineage manifest switches source inodes.  The runtime parameter is
	 * deliberately global and experimental so an otherwise identical cohort
	 * can measure normal filemap policy against demand-only VM_RAND_READ. */
	if (run_readahead && !no_readahead &&
	    !(vmf->vma->vm_flags & VM_RAND_READ))
		lineage_run_readahead(&mapping, offset);
	if (no_readahead || run_readahead) {
		source_vm_flags = source_vma.vm_flags;
		source_vm_flags &= ~(VM_SEQ_READ | VM_HUGEPAGE);
		source_vm_flags |= VM_RAND_READ;
		/* source_vma is a private stack copy, not a live VMA registered in
		 * the maple tree.  vm_flags_set()/clear() would incorrectly enter
		 * the live-VMA write-lock protocol through the copied vm_mm and WARN.
		 * Use the same immutable-field memcpy discipline as vm_file/pgoff. */
		memcpy((char *)&source_vma +
		       offsetof(struct vm_area_struct, vm_flags),
		       &source_vm_flags, sizeof(source_vm_flags));
	}

	memcpy(&source_vmf, vmf, sizeof(source_vmf));
	memcpy((char *)&source_vmf + offsetof(struct vm_fault, vma),
	       &(struct vm_area_struct *){ &source_vma },
	       sizeof(struct vm_area_struct *));
	memcpy((char *)&source_vmf + offsetof(struct vm_fault, pgoff),
	       &(pgoff_t){ source_byte_offset >> PAGE_SHIFT }, sizeof(pgoff_t));
	/* filemap_fault() may release the fault lock before blocking for I/O.
	 * That is unsafe here because source_vmf.vma is a synthetic VMA: with
	 * FAULT_FLAG_VMA_LOCK, release_fault_lock() would call vma_end_read() on
	 * the copied vm_refcnt instead of the live SnapWeave VMA.  The real read
	 * reference would then leak and exit_mmap() would wait forever in
	 * __vma_start_exclude_readers().
	 *
	 * Keep ownership of the caller's fault lock in the generic MM fault path.
	 * Clearing ALLOW_RETRY prevents the normal I/O unlock path; clearing
	 * KILLABLE also prevents lock_folio_maybe_drop_mmap() from releasing the
	 * synthetic VMA lock on an interrupted folio wait.  A cold fault may block
	 * while holding one VMA read lock, just as fault handlers which cannot
	 * retry are permitted to do, but the lock is released exactly once by the
	 * outer fault path. */
	source_vmf.flags &= ~(FAULT_FLAG_ALLOW_RETRY | FAULT_FLAG_KILLABLE |
			      FAULT_FLAG_INTERRUPTIBLE | FAULT_FLAG_RETRY_NOWAIT);

#ifdef LINEAGE_HAVE_NATIVE_READAHEAD
	if (READ_ONCE(enable_native_run_readahead)) {
		struct filemap_readahead_bounds bounds;
		u64 source_start = mapping.source_byte_offset -
			(offset - mapping.run_start);

		bounds.start = source_start >> PAGE_SHIFT;
		bounds.end = bounds.start +
			((mapping.run_end - mapping.run_start) >> PAGE_SHIFT);
		atomic64_inc(&native_ra_fault_calls);
		ret = filemap_fault_bounded(&source_vmf, &bounds);
	} else
#endif
		ret = filemap_fault(&source_vmf);
	if (enable_file_rmap && (ret & VM_FAULT_LOCKED) && source_vmf.page &&
	    folio_test_large(page_folio(source_vmf.page)))
		atomic64_inc(&rmap_large_folio_faults);
	VM_WARN_ON_ONCE(ret & VM_FAULT_RETRY);
	/* filemap_fault() returns the selected, locked source page through its
	 * vm_fault argument.  Hand it back to the generic completion path for
	 * the real SnapWeave VMA. */
	vmf->page = source_vmf.page;
	return ret;
}

/*
 * Map source folios that are already resident in page cache.  A fault-around
 * window is expressed in the SnapWeave VMA's pgoff space, but
 * filemap_map_pages() expects the selected source file's pgoff space and uses
 * the source VMA's vm_start/vm_pgoff pair to recover target virtual addresses.
 *
 * Only the maximal manifest run containing the fault is eligible.  Clipping
 * here is essential: adjacent guest pages can resolve to another inode or to
 * a non-affine source offset, and mapping across that boundary would silently
 * install the wrong folio.
 */
static vm_fault_t lineage_map_pages(struct vm_fault *vmf,
				    pgoff_t start_pgoff,
				    pgoff_t end_pgoff)
{
	struct lineage_ctx *ctx = lineage_vma_ctx(vmf->vma);
	struct lineage_mapping mapping;
	struct vm_area_struct source_vma;
	struct vm_fault source_vmf;
	struct file *source;
	pgoff_t guest_run_start;
	pgoff_t guest_run_end;
	pgoff_t source_run_start;
	pgoff_t source_start;
	pgoff_t source_end;
	unsigned long source_vm_start;
	unsigned long source_vm_end;
	u64 fault_offset;
	u64 source_run_byte_offset;
	u64 vma_offset;
	u64 vma_end_offset;
	vm_fault_t ret;

	if (!READ_ONCE(enable_map_pages))
		return 0;

	if ((u64)vmf->pgoff >= (ctx->size >> PAGE_SHIFT))
		return 0;
	fault_offset = (u64)vmf->pgoff << PAGE_SHIFT;
	if (fault_offset >= ctx->size ||
	    lineage_resolve(ctx, fault_offset, &mapping))
		return 0;

	/* The manifest run may extend outside this live VMA after a split.
	 * Clip both the helper's synthetic VMA and its candidate page window.
	 * Object offsets are absolute, not relative to the split VMA start. */
	vma_offset = (u64)vmf->vma->vm_pgoff << PAGE_SHIFT;
	vma_end_offset = vma_offset + vmf->vma->vm_end - vmf->vma->vm_start;
	mapping.run_start = max(mapping.run_start, vma_offset);
	mapping.run_end = min(mapping.run_end, vma_end_offset);

	source_run_byte_offset = mapping.source_byte_offset -
		(fault_offset - mapping.run_start);
	if (!lineage_page_aligned(mapping.run_start) ||
	    !lineage_page_aligned(mapping.run_end) ||
	    !lineage_page_aligned(source_run_byte_offset))
		return 0;

	guest_run_start = mapping.run_start >> PAGE_SHIFT;
	guest_run_end = (mapping.run_end >> PAGE_SHIFT) - 1;
	start_pgoff = max(start_pgoff, guest_run_start);
	end_pgoff = min(end_pgoff, guest_run_end);
	if (start_pgoff > end_pgoff)
		return 0;

	source_run_start = source_run_byte_offset >> PAGE_SHIFT;
	source_start = source_run_start + (start_pgoff - guest_run_start);
	source_end = source_run_start + (end_pgoff - guest_run_start);
	source_vm_start = vmf->vma->vm_start + mapping.run_start - vma_offset;
	source_vm_end = vmf->vma->vm_start + mapping.run_end - vma_offset;
	source = mapping.source;

	/* These are private stack copies.  Keep the live SnapWeave VMA intact
	 * while presenting filemap_map_pages() with one affine source-file run. */
	memcpy(&source_vma, vmf->vma, sizeof(source_vma));
	memcpy((char *)&source_vma + offsetof(struct vm_area_struct, vm_file),
	       &source, sizeof(source));
	memcpy((char *)&source_vma + offsetof(struct vm_area_struct, vm_start),
	       &source_vm_start, sizeof(source_vm_start));
	memcpy((char *)&source_vma + offsetof(struct vm_area_struct, vm_end),
	       &source_vm_end, sizeof(source_vm_end));
	memcpy((char *)&source_vma + offsetof(struct vm_area_struct, vm_pgoff),
	       &source_run_start, sizeof(source_run_start));

	memcpy(&source_vmf, vmf, sizeof(source_vmf));
	memcpy((char *)&source_vmf + offsetof(struct vm_fault, vma),
	       &(struct vm_area_struct *){ &source_vma },
	       sizeof(struct vm_area_struct *));
	memcpy((char *)&source_vmf + offsetof(struct vm_fault, pgoff),
	       &(pgoff_t){ mapping.source_byte_offset >> PAGE_SHIFT },
	       sizeof(pgoff_t));

	atomic64_inc(&map_pages_calls);
	atomic64_add(end_pgoff - start_pgoff + 1,
		     &map_pages_candidate_pages);
	ret = filemap_map_pages(&source_vmf, source_start, source_end);
	/* filemap_map_pages() can install and consume the preallocated PTE page.
	 * Propagate ownership back so do_fault() neither leaks nor double-frees it. */
	vmf->prealloc_pte = source_vmf.prealloc_pte;
	return ret;
}

static void lineage_vma_open(struct vm_area_struct *vma)
{
	struct lineage_vma_state *state = vma->vm_private_data;

	if (state)
		kref_get(&state->refs);
}

static void lineage_vma_close(struct vm_area_struct *vma)
{
	struct lineage_vma_state *state = vma->vm_private_data;

	if (!state)
		return;

	kref_put(&state->refs, lineage_vma_state_release);
	vma->vm_private_data = NULL;
}

static const char *lineage_vma_name(struct vm_area_struct *vma)
{
	return "snapweave";
}

static const struct vm_operations_struct lineage_vm_ops = {
	.open = lineage_vma_open,
	.close = lineage_vma_close,
	.fault = lineage_fault,
	.map_pages = lineage_map_pages,
	.name = lineage_vma_name,
};

#ifdef LINEAGE_HAVE_FILE_RMAP
static void lineage_file_rmap_unlink(struct vm_area_struct *vma)
{
	struct lineage_vma_state *state = vma->vm_private_data;

	if (state)
		lineage_unregister_file_rmap(state);
}

static pgoff_t lineage_file_rmap_offset(struct vm_area_struct *vma,
	unsigned long address, unsigned long *run_end)
{
	struct lineage_ctx *ctx = lineage_vma_ctx(vma);
	struct lineage_mapping mapping;
	u64 offset = ((u64)vma->vm_pgoff << PAGE_SHIFT) + address - vma->vm_start;

	if (address < vma->vm_start || address >= vma->vm_end ||
	    offset >= ctx->size || lineage_resolve(ctx, offset, &mapping)) {
		*run_end = address;
		return ULONG_MAX;
	}
	*run_end = min_t(unsigned long, vma->vm_end,
		address + mapping.run_end - offset);
	return mapping.source_byte_offset >> PAGE_SHIFT;
}

static int lineage_fixed_may_split(struct vm_area_struct *vma, unsigned long address)
{
	return -EOPNOTSUPP;
}

static int lineage_fixed_mprotect(struct vm_area_struct *vma,
	unsigned long start, unsigned long end, unsigned long newflags)
{
	return -EOPNOTSUPP;
}

static void lineage_file_rmap_mappings(struct vm_area_struct *vma,
	void (*visit)(struct mm_struct *, struct address_space *))
{
	struct lineage_ctx *ctx = lineage_vma_ctx(vma);
	u32 i;

	/* mm_take/drop_all_locks uses per-mapping marks to suppress duplicates. */
	for (i = 0; i < ctx->nr_sources; i++)
		visit(vma->vm_mm, ctx->sources[i].file->f_mapping);
}

static const struct vm_operations_struct lineage_file_rmap_vm_ops = {
	.open = lineage_vma_open,
	.close = lineage_vma_close,
	.fault = lineage_fault,
	.map_pages = lineage_map_pages,
	.name = lineage_vma_name,
	.may_split = lineage_fixed_may_split,
	.mprotect = lineage_fixed_mprotect,
	.file_rmap_unlink = lineage_file_rmap_unlink,
	.file_rmap_offset = lineage_file_rmap_offset,
	.file_rmap_mappings = lineage_file_rmap_mappings,
};

static struct lineage_rmap_registration *lineage_register_runs(struct vm_area_struct *vma)
{
	struct lineage_vma_state *state = vma->vm_private_data;
	struct lineage_ctx *ctx = state->ctx;
	struct lineage_rmap_run *runs;
	struct lineage_rmap_registration *registration = ERR_PTR(-EINVAL);
	unsigned int count = 0;
	u64 cursor = 0;

	runs = kvmalloc_array(2 * ctx->nr_extents + 1, sizeof(*runs), GFP_KERNEL);
	if (!runs)
		return ERR_PTR(-ENOMEM);
	while (cursor < ctx->size) {
		struct lineage_mapping mapping;
		struct lineage_rmap_run run;

		if (lineage_resolve(ctx, cursor, &mapping) || mapping.run_end <= cursor)
			goto out;
		run.file = mapping.source;
		run.address = vma->vm_start + cursor;
		run.pages = (mapping.run_end - cursor) >> PAGE_SHIFT;
		run.pgoff = mapping.source_byte_offset >> PAGE_SHIFT;
		/* Preserve manifest boundaries: file_rmap_offset() uses the same
		 * bounds to limit a large-folio PTE walk to this one reverse run. */
		runs[count++] = run;
		cursor = mapping.run_end;
	}
	registration = lineage_rmap_register(vma, runs, count);
out:
	kvfree(runs);
	return registration;
}
static int lineage_register_file_rmap(struct vm_area_struct *vma)
{
	struct lineage_vma_state *state = vma->vm_private_data;
	struct lineage_rmap_registration *registration;
#if defined(LINEAGE_FILE_RMAP_API) && LINEAGE_FILE_RMAP_API >= 2
	struct lineage_ctx *ctx = state->ctx;
	struct lineage_vma_state *peer;

	mutex_lock(&ctx->lock);
	peer = list_first_entry_or_null(&ctx->rmap_members, struct lineage_vma_state,
					rmap_member);
	if (peer)
		registration = lineage_rmap_reuse(vma, peer->registration);
	else
#endif
		registration = lineage_register_runs(vma);

	if (!IS_ERR(registration)) {
		state->registration = registration;
#if defined(LINEAGE_FILE_RMAP_API) && LINEAGE_FILE_RMAP_API >= 2
		list_add(&state->rmap_member, &ctx->rmap_members);
#endif
	}
#if defined(LINEAGE_FILE_RMAP_API) && LINEAGE_FILE_RMAP_API >= 2
	mutex_unlock(&ctx->lock);
#endif
	return PTR_ERR_OR_ZERO(registration);
}

#endif

static int lineage_mmap(struct file *file, struct vm_area_struct *vma)
{
	struct lineage_ctx *owner = file->private_data;
	struct lineage_ctx *ctx;
	struct lineage_vma_state *state;
	u64 length = vma->vm_end - vma->vm_start;

	if (vma->vm_flags & VM_SHARED)
		pr_info("mmap rejected: MAP_SHARED is not supported\n");
	if (vma->vm_flags & VM_SHARED)
		return -EINVAL;
	/* mmap starts at logical page zero. Subsequent VMA splits may advance
	 * vm_pgoff, but arbitrary initial device offsets are not supported. */
	if (vma->vm_pgoff)
		return -EINVAL;

	mutex_lock(&owner->lock);
	ctx = owner->shared_layout ? owner->shared_layout : owner;
	if (!ctx->sealed || !ctx->size || length != ctx->size) {
		pr_info("mmap rejected: sealed=%d ctx_size=%llu length=%llu\n",
			ctx->sealed, ctx->size, length);
		mutex_unlock(&owner->lock);
		return -EINVAL;
	}
	mutex_unlock(&owner->lock);

	state = kzalloc(sizeof(*state), GFP_KERNEL);
	if (!state)
		return -ENOMEM;
	kref_init(&state->refs);
	state->ctx = ctx;
	lineage_ctx_get(ctx);
	vma->vm_ops = &lineage_vm_ops;
	vma->vm_private_data = state;
	vm_flags_set(vma, VM_DONTEXPAND | VM_DONTDUMP | VM_DONTCOPY);
#ifdef LINEAGE_HAVE_FILE_RMAP
	if (enable_file_rmap) {
		int ret;

		vma->vm_ops = &lineage_file_rmap_vm_ops;
		ret = lineage_register_file_rmap(vma);
		if (ret) {
			vma->vm_private_data = NULL;
			vma->vm_ops = NULL;
			kref_put(&state->refs, lineage_vma_state_release);
			return ret;
		}
	}
#endif
	return 0;
}

/* Validation walks an already ordered index, never constructs another one. */
struct lineage_index_validation {
	struct lineage_ctx *ctx;
	u32 count;
	u64 end;
};

static size_t lineage_index_slots(u32 layout, u32 count)
{
	return layout ? lineage_tree_nodes(count) * LINEAGE_TREE_KEYS : count;
}

static size_t lineage_disk_bytes(u32 version, size_t slots)
{
	return slots * (version == 2 ? sizeof(struct lineage_disk_key_v2) :
				       sizeof(struct lineage_extent));
}

static int lineage_validate_key(struct lineage_index_validation *v,
				struct lineage_extent *e)
{
	u64 length;
	if (e->sorted_index == v->ctx->nr_extents) {
		/* Unused tree slots must be canonical zero payloads. */
		return v->count == v->ctx->nr_extents && !e->start && !e->end &&
			!e->source_offset && !e->source_id ? 0 : -EINVAL;
	}
	if (e->sorted_index != v->count || e->start < v->end ||
	    e->end <= e->start || e->end > v->ctx->size ||
	    !lineage_page_aligned(e->start) || !lineage_page_aligned(e->end) ||
	    !lineage_page_aligned(e->source_offset) ||
	    e->source_id >= v->ctx->nr_sources ||
	    (!v->ctx->has_default && e->start != v->end))
		return -EINVAL;
	length = e->end - e->start;
	if (e->source_offset > U64_MAX - length ||
	    e->source_offset + length > i_size_read(file_inode(v->ctx->sources[e->source_id].file)))
		return -EINVAL;
	v->end = e->end;
	v->count++;
	return 0;
}

static int lineage_validate_slot(void *data, u32 slot, bool packed,
		struct lineage_index_validation *v)
{
	struct lineage_extent *e;
	if (packed) {
		struct lineage_extent key = lineage_unpack_key((struct lineage_disk_key_v2 *)data + slot);
		return lineage_validate_key(v, &key);
	}
	e = (struct lineage_extent *)data + slot;
	e->start = le64_to_cpu((__force __le64)e->start);
	e->end = le64_to_cpu((__force __le64)e->end);
	e->source_offset = le64_to_cpu((__force __le64)e->source_offset);
	e->source_id = le32_to_cpu((__force __le32)e->source_id);
	e->sorted_index = le32_to_cpu((__force __le32)e->sorted_index);
	return lineage_validate_key(v, e);
}

static int lineage_validate_tree(void *data, bool packed, u32 count,
				u64 node, struct lineage_index_validation *v)
{
	unsigned int k;
	int ret;
	if (node >= count)
		return 0;
	for (k = 0; k < LINEAGE_TREE_KEYS; k++) {
		ret = lineage_validate_tree(data, packed, count,
			node * LINEAGE_TREE_FANOUT + 1 + k, v);
		if (ret)
			return ret;
		ret = lineage_validate_slot(data, node * LINEAGE_TREE_KEYS + k, packed, v);
		if (ret)
			return ret;
	}
	return lineage_validate_tree(data, packed, count,
		node * LINEAGE_TREE_FANOUT + LINEAGE_TREE_FANOUT, v);
}

static bool lineage_layout_matches(struct lineage_ctx *a, struct lineage_ctx *b)
{
	u32 i;

	if (file_inode(a->index_file) != file_inode(b->index_file) ||
	    !uid_eq(a->cache_fsuid, b->cache_fsuid) ||
	    !gid_eq(a->cache_fsgid, b->cache_fsgid) ||
	    a->size != b->size || a->nr_sources != b->nr_sources ||
	    a->nr_extents != b->nr_extents || a->index_bytes != b->index_bytes ||
	    a->use_lookup_tree != b->use_lookup_tree ||
	    a->default_source != b->default_source ||
	    a->default_source_offset != b->default_source_offset)
		return false;
	for (i = 0; i < a->nr_sources; i++)
		if (file_inode(a->sources[i].file) != file_inode(b->sources[i].file) ||
		    a->source_sizes[i] != b->source_sizes[i])
			return false;
	return true;
}

/* Caller holds cache lock. Active references survive this removal. */
static void lineage_layout_evict(struct lineage_ctx *ctx)
{
	list_del_init(&ctx->cache_link);
	lineage_layout_cache_count--;
	lineage_layout_cache_bytes -= ctx->index_bytes;
	atomic64_inc(&layout_cache_evictions);
	lineage_ctx_put(ctx);
}

static void lineage_layout_clear(bool all)
{
	struct lineage_ctx *ctx, *next;

	mutex_lock(&lineage_layout_cache_lock);
	list_for_each_entry_safe(ctx, next, &lineage_layout_cache, cache_link)
		if (all || (uid_eq(ctx->cache_fsuid, current_fsuid()) &&
			    gid_eq(ctx->cache_fsgid, current_fsgid())))
			lineage_layout_evict(ctx);
	mutex_unlock(&lineage_layout_cache_lock);
}

/* ioctl_lock serializes this operation against all configuration ioctls.
 * No user copies are made with owner->lock held (mmap_lock ordering).
 */
static long lineage_acquire_layout(struct lineage_ctx *owner,
				  struct snapweave_layout *req, void __user *argp)
{
	struct lineage_ctx *candidate = NULL, *shared = NULL, *entry;
	struct lineage_index_validation v;
	struct file *index;
	s32 fds[LINEAGE_RAM_MAX_SOURCES];
	size_t slots, expected;
	loff_t pos = 0;
	u32 i;
	long ret;
	void *data;

	if ((req->version != 1 && req->version != 2) || req->flags || req->reserved ||
	    !req->bytes || !lineage_page_aligned(req->bytes) ||
	    !req->nr_sources || req->nr_sources > LINEAGE_RAM_MAX_SOURCES ||
	    req->default_source >= req->nr_sources ||
	    !lineage_page_aligned(req->default_source_offset) ||
	    req->count > LINEAGE_RAM_MAX_EXTENTS || req->layout > 1 ||
	    req->layout != (u32)READ_ONCE(lookup_btree))
		return -EINVAL;
	slots = lineage_index_slots(req->layout, req->count);
	expected = lineage_disk_bytes(req->version, slots);
	if (req->index_bytes != expected)
		return -EINVAL;
	mutex_lock(&owner->lock);
	ret = owner->size || owner->nr_sources || owner->sealed ? -EBUSY : 0;
	mutex_unlock(&owner->lock);
	if (ret)
		return ret;
	if (copy_from_user(fds, u64_to_user_ptr(req->sources),
			   req->nr_sources * sizeof(fds[0])))
		return -EFAULT;
	candidate = kzalloc(sizeof(*candidate), GFP_KERNEL);
	if (!candidate)
		return -ENOMEM;
	kref_init(&candidate->refs);
	mutex_init(&candidate->lock);
	mutex_init(&candidate->ioctl_lock);
#if defined(LINEAGE_FILE_RMAP_API) && LINEAGE_FILE_RMAP_API >= 2
	INIT_LIST_HEAD(&candidate->rmap_members);
#endif
	INIT_LIST_HEAD(&candidate->cache_link);
	candidate->size = req->bytes;
	candidate->nr_extents = req->count;
	candidate->has_default = true;
	candidate->default_source = req->default_source;
	candidate->default_source_offset = req->default_source_offset;
	candidate->index_bytes = expected;
	candidate->use_lookup_tree = req->layout;
	candidate->cache_fsuid = current_fsuid();
	candidate->cache_fsgid = current_fsgid();
	for (i = 0; i < req->nr_sources; i++) {
		struct file *source = fget(fds[i]);

		ret = -EBADF;
		if (!source)
			goto out;
		if (!(source->f_mode & FMODE_READ) ||
		    !S_ISREG(file_inode(source)->i_mode)) {
			fput(source);
			goto out;
		}
		if ((READ_ONCE(enable_run_readahead) ||
		     READ_ONCE(enable_native_run_readahead)) &&
		    mapping_min_folio_order(source->f_mapping)) {
			fput(source);
			ret = -EOPNOTSUPP;
			goto out;
		}
		candidate->sources[i].file = source;
		candidate->source_sizes[i] = i_size_read(file_inode(source));
		candidate->nr_sources++;
	}
	ret = -EINVAL;
	if (req->default_source_offset > U64_MAX - req->bytes ||
	    req->default_source_offset + req->bytes >
	    candidate->source_sizes[req->default_source])
		goto out;
	index = fget(req->index_fd);
	ret = -EBADF;
	if (!index)
		goto out;
	if (!(index->f_mode & FMODE_READ) ||
	    !S_ISREG(file_inode(index)->i_mode)) {
		fput(index);
		goto out;
	}
	/* Both guards are needed: a writable shared mmap may outlive its FD.
	 * Hold them until the last cache/FD/VMA reference goes away. Inode pins
	 * also prevent inode-number reuse and make path replacement a cache miss.
	 */
	ret = deny_write_access(index);
	if (ret) {
		fput(index);
		goto out;
	}
	ret = mapping_deny_writable(index->f_mapping);
	if (ret) {
		allow_write_access(index);
		fput(index);
		goto out;
	}
	candidate->index_file = index;
	ret = -EINVAL;
	if (i_size_read(file_inode(index)) != expected)
		goto out;
	mutex_lock(&lineage_layout_cache_lock);
	list_for_each_entry(entry, &lineage_layout_cache, cache_link) {
		if (lineage_layout_matches(entry, candidate)) {
			shared = entry;
			lineage_ctx_get(shared);
			list_move(&shared->cache_link, &lineage_layout_cache);
			req->flags = LINEAGE_RAM_LAYOUT_HIT;
			atomic64_inc(&layout_cache_hits);
			goto unlock;
		}
	}
	atomic64_inc(&layout_cache_misses);
	data = expected ? kvmalloc(expected, GFP_KERNEL) : NULL;
	ret = -ENOMEM;
	if (expected && !data)
		goto unlock;
	if (req->version == 2) {
		candidate->packed_keys = data;
		candidate->lookup_tree_nodes = lineage_tree_nodes(req->count);
	} else if (req->layout) {
		candidate->lookup_tree = data;
		candidate->lookup_tree_nodes = lineage_tree_nodes(req->count);
	} else {
		candidate->extents = data;
		candidate->extent_capacity = req->count;
	}
	while (pos < expected) {
		ssize_t n = kernel_read(index, (char *)data + pos, expected - pos, &pos);

		if (n <= 0) {
			ret = n ? n : -EIO;
			goto unlock;
		}
	}
	v = (struct lineage_index_validation){ .ctx = candidate };
	ret = 0;
	if (req->layout)
		ret = lineage_validate_tree(data, req->version == 2, candidate->lookup_tree_nodes, 0, &v);
	else
		for (i = 0; i < req->count && !ret; i++)
			ret = lineage_validate_slot(data, i, req->version == 2, &v);
	if (!ret && v.count != req->count)
		ret = -EINVAL;
	if (ret)
		goto unlock;
	candidate->sealed = true;
	candidate->prebuilt_index = true;
	while (lineage_layout_cache_count >= LINEAGE_LAYOUT_CACHE_ENTRIES ||
	       lineage_layout_cache_bytes + expected > LINEAGE_LAYOUT_CACHE_BYTES)
		lineage_layout_evict(list_last_entry(&lineage_layout_cache,
						    struct lineage_ctx, cache_link));
	shared = candidate;
	lineage_ctx_get(shared); /* caller reference; original belongs to cache */
	list_add(&shared->cache_link, &lineage_layout_cache);
	lineage_layout_cache_count++;
	lineage_layout_cache_bytes += expected;
	candidate = NULL;
	atomic64_inc(&lookup_prebuilt_seals);
	if (shared->use_lookup_tree)
		atomic64_inc(&lookup_tree_seals);
	else
		atomic64_inc(&lookup_array_seals);
unlock:
	mutex_unlock(&lineage_layout_cache_lock);
	if (shared) {
		/* Copyout failure leaves owner fresh; a validated cache entry may
		 * remain, bounded by the same LRU limits as successful acquisitions.
		 */
		if (copy_to_user(argp, req, sizeof(*req))) {
			lineage_ctx_put(shared);
			ret = -EFAULT;
		} else {
			mutex_lock(&owner->lock);
			owner->shared_layout = shared;
			owner->size = shared->size;
			owner->sealed = true;
			mutex_unlock(&owner->lock);
			ret = 0;
		}
	}
out:
	if (candidate)
		lineage_ctx_put(candidate);
	return ret;
}

static long lineage_ioctl(struct file *file, unsigned int cmd,
				  unsigned long arg)
{
	struct lineage_ctx *ctx = file->private_data;
	void __user *argp = (void __user *)arg;
	union {
		struct snapweave_size size;
		struct snapweave_source source;
		struct snapweave_extent extent;
		struct snapweave_extent_batch batch;
		struct snapweave_default default_source;
		struct snapweave_index index;
		struct snapweave_layout layout;
	} request = {};
	struct snapweave_extent *batch_inputs = NULL;
	void *index_input = NULL;
	size_t request_bytes;
	long ret = 0;
	bool profile_load = READ_ONCE(profile_forward_lookup) && cmd == LINEAGE_RAM_LOAD_INDEX;
	u64 load_started = 0;

	pr_info("ioctl enter: pid=%d comm=%s ctx=%px file=%px cmd=0x%x type=0x%x nr=0x%x dir=0x%x size=%llu sources=%u extents=%u sealed=%d\n",
		current->pid, current->comm, ctx, file, cmd,
		_IOC_TYPE(cmd), _IOC_NR(cmd), _IOC_DIR(cmd),
		ctx ? ctx->size : 0, ctx ? ctx->nr_sources : 0,
		ctx ? ctx->nr_extents : 0, ctx ? ctx->sealed : 0);

	if (_IOC_TYPE(cmd) != LINEAGE_RAM_IOC_MAGIC) {
		pr_info("ioctl reject: wrong type cmd=0x%x expected_type=0x%x\n",
			cmd, LINEAGE_RAM_IOC_MAGIC);
		return -ENOTTY;
	}

	/* Do not access user memory while holding ctx->lock: .mmap is called
	 * under mmap_lock and takes that inner lock. Even a nominally resident
	 * copy_from/to_user can fault and take mmap_lock in the opposite order.
	 * A separate ioctl-only mutex keeps ADD_SOURCE copyout/rollback atomic
	 * with respect to concurrent configuration and SEAL.
	 */
	if (profile_load)
		load_started = ktime_get_ns();
	mutex_lock(&ctx->ioctl_lock);
	switch (cmd) {
	case LINEAGE_RAM_SET_SIZE:
		request_bytes = sizeof(request.size);
		break;
	case LINEAGE_RAM_ADD_SOURCE:
		request_bytes = sizeof(request.source);
		break;
	case LINEAGE_RAM_ADD_EXTENT:
		request_bytes = sizeof(request.extent);
		break;
	case LINEAGE_RAM_ADD_EXTENTS_BATCH:
		request_bytes = sizeof(request.batch);
		break;
	case LINEAGE_RAM_SET_DEFAULT:
		request_bytes = sizeof(request.default_source);
		break;
	case LINEAGE_RAM_LOAD_INDEX:
		request_bytes = sizeof(request.index);
		break;
	case LINEAGE_RAM_ACQUIRE_LAYOUT:
		request_bytes = sizeof(request.layout);
		break;
	case LINEAGE_RAM_CLEAR_LAYOUT_CACHE:
		request_bytes = 0;
		break;
	case LINEAGE_RAM_SEAL:
		request_bytes = 0;
		break;
	default:
		ret = -ENOTTY;
		goto out_ioctl;
	}
	if (request_bytes && copy_from_user(&request, argp, request_bytes)) {
		ret = -EFAULT;
		goto out_ioctl;
	}
	if (cmd == LINEAGE_RAM_ACQUIRE_LAYOUT) {
		ret = lineage_acquire_layout(ctx, &request.layout, argp);
		goto out_ioctl;
	}
	if (cmd == LINEAGE_RAM_CLEAR_LAYOUT_CACHE) {
		lineage_layout_clear(false);
		goto out_ioctl;
	}
	if (cmd == LINEAGE_RAM_ADD_EXTENTS_BATCH) {
		if (request.batch.reserved || request.batch.count > LINEAGE_RAM_MAX_EXTENTS ||
		    (request.batch.count && !request.batch.extents)) {
			ret = -EINVAL;
			goto out_ioctl;
		}
		if (request.batch.count) {
			batch_inputs = kvmalloc_array(request.batch.count,
						     sizeof(*batch_inputs), GFP_KERNEL);
			if (!batch_inputs) {
				ret = -ENOMEM;
				goto out_ioctl;
			}
			if (copy_from_user(batch_inputs, u64_to_user_ptr(request.batch.extents),
					   request.batch.count * sizeof(*batch_inputs))) {
				ret = -EFAULT;
				goto out_ioctl;
			}
		}
	}
	if (cmd == LINEAGE_RAM_LOAD_INDEX) {
		size_t slots, expected;
		if ((request.index.version != 1 && request.index.version != 2) || request.index.reserved ||
		    request.index.layout > 1 || request.index.count > LINEAGE_RAM_MAX_EXTENTS) {
			ret = -EINVAL;
			goto out_ioctl;
		}
		slots = lineage_index_slots(request.index.layout, request.index.count);
		expected = lineage_disk_bytes(request.index.version, slots);
		if (request.index.bytes != expected || (expected && !request.index.data)) {
			ret = -EINVAL;
			goto out_ioctl;
		}
		if (expected) {
			index_input = kvmalloc(expected, GFP_KERNEL);
			if (!index_input) { ret = -ENOMEM; goto out_ioctl; }
			if (copy_from_user(index_input, u64_to_user_ptr(request.index.data), expected)) {
				ret = -EFAULT;
				goto out_ioctl;
			}
		}
	}
	mutex_lock(&ctx->lock);
	if (ctx->sealed && cmd != LINEAGE_RAM_SEAL) {
		ret = -EBUSY;
		goto out;
	}
	if (ctx->prebuilt_index && cmd != LINEAGE_RAM_SEAL) {
		ret = -EBUSY;
		goto out;
	}

	switch (cmd) {
	case LINEAGE_RAM_SET_SIZE: {
		struct snapweave_size config = request.size;
		if (!config.bytes || !lineage_page_aligned(config.bytes) ||
		    ctx->size || ctx->nr_extents) {
			pr_info("SET_SIZE rejected: bytes=%llu ctx_size=%llu extents=%u\n",
				config.bytes, ctx->size, ctx->nr_extents);
			ret = -EINVAL;
			break;
		}
		ctx->extent_capacity = 16;
		ctx->extents = kcalloc(ctx->extent_capacity,
					       sizeof(*ctx->extents), GFP_KERNEL);
		if (!ctx->extents) {
			ctx->extent_capacity = 0;
			ret = -ENOMEM;
			break;
		}
		ctx->size = config.bytes;
		pr_info("SET_SIZE complete: pid=%d ctx=%px bytes=%llu\n",
			current->pid, ctx, ctx->size);
		break;
	}
	case LINEAGE_RAM_ADD_SOURCE: {
		struct snapweave_source source = request.source;
		struct file *source_file;
		if (!ctx->size || ctx->nr_sources >= LINEAGE_RAM_MAX_SOURCES) {
			pr_info("ADD_SOURCE rejected: ctx_size=%llu sources=%u\n",
				ctx->size, ctx->nr_sources);
			ret = -EINVAL;
			break;
		}

		/* Keep an owned reference; fget/fput also work on older hosts. */
		source_file = fget(source.fd);
		if (!source_file) {
			ret = -EBADF;
			break;
		}
		if (!S_ISREG(file_inode(source_file)->i_mode)) {
			pr_info("ADD_SOURCE rejected: fd=%d is not a regular file\n",
				source.fd);
			fput(source_file);
			ret = -EINVAL;
			break;
		}
		if ((READ_ONCE(enable_run_readahead) ||
		     READ_ONCE(enable_native_run_readahead)) &&
		    mapping_min_folio_order(source_file->f_mapping)) {
			fput(source_file);
			ret = -EOPNOTSUPP;
			break;
		}

		source.source_id = ctx->nr_sources;
		ctx->sources[ctx->nr_sources++].file = source_file;
		pr_info("ADD_SOURCE complete: pid=%d ctx=%px source_id=%u fd=%d\n",
			current->pid, ctx, source.source_id, source.fd);
		request.source = source;
		break;
	}
	case LINEAGE_RAM_ADD_EXTENT: {
		struct snapweave_extent input = request.extent;
		struct lineage_extent *extent;
		struct lineage_extent *last;
		u32 new_capacity;
		struct lineage_extent *grown;

		if (!ctx->size || !input.bytes ||
		    !lineage_page_aligned(input.gpa_offset) ||
		    !lineage_page_aligned(input.bytes) ||
		    !lineage_page_aligned(input.source_offset) ||
		    input.source_id >= ctx->nr_sources ||
		    input.bytes > ctx->size ||
		    input.gpa_offset > ctx->size - input.bytes ||
		    ctx->nr_extents >= LINEAGE_RAM_MAX_EXTENTS) {
			pr_info("ADD_EXTENT rejected: gpa=%llu bytes=%llu source_offset=%llu source_id=%u size=%llu sources=%u extents=%u\n",
				input.gpa_offset, input.bytes, input.source_offset,
				input.source_id, ctx->size, ctx->nr_sources, ctx->nr_extents);
			ret = -EINVAL;
			break;
		}
		if (ctx->nr_extents) {
			last = &ctx->extents[ctx->nr_extents - 1];
			if (input.gpa_offset < last->end) {
				pr_info("ADD_EXTENT rejected: overlap gpa=%llu last_end=%llu\n",
					input.gpa_offset, last->end);
				ret = -EINVAL;
				break;
			}
		}
		if (ctx->nr_extents == ctx->extent_capacity) {
			new_capacity = min_t(u32, ctx->extent_capacity * 2,
					     LINEAGE_RAM_MAX_EXTENTS);
			grown = krealloc(ctx->extents,
					 new_capacity * sizeof(*ctx->extents), GFP_KERNEL);
			if (!grown) {
				pr_info("ADD_EXTENT rejected: capacity growth from %u failed\n",
					ctx->extent_capacity);
				ret = -ENOMEM;
				break;
			}
			ctx->extents = grown;
			ctx->extent_capacity = new_capacity;
		}

		extent = &ctx->extents[ctx->nr_extents];
		extent->start = input.gpa_offset;
		extent->end = input.gpa_offset + input.bytes;
		extent->source_offset = input.source_offset;
		extent->source_id = input.source_id;
		ctx->nr_extents++;
		pr_info("ADD_EXTENT complete: pid=%d ctx=%px gpa=%llu bytes=%llu source_id=%u source_offset=%llu count=%u\n",
			current->pid, ctx, input.gpa_offset, input.bytes,
			input.source_id, input.source_offset, ctx->nr_extents);
		break;
	}
	case LINEAGE_RAM_ADD_EXTENTS_BATCH: {
		struct snapweave_extent_batch batch = request.batch;
		struct snapweave_extent *inputs = batch_inputs;
		struct lineage_extent *grown;
		u32 i;
		u32 new_capacity;

		if (batch.reserved || batch.count > LINEAGE_RAM_MAX_EXTENTS -
		    ctx->nr_extents ||
		    (batch.count && !batch.extents)) {
			pr_info("ADD_EXTENTS_BATCH rejected: count=%u extents=%u size=%llu\n",
				batch.count, ctx->nr_extents, ctx->size);
			ret = -EINVAL;
			break;
		}
		if (!batch.count)
			break;

		/* Validate the whole batch before changing the context. */
		for (i = 0; i < batch.count; i++) {
			struct snapweave_extent *input = &inputs[i];
			u64 previous_end = 0;

			if (i) {
				struct snapweave_extent *previous = &inputs[i - 1];
				previous_end = previous->gpa_offset + previous->bytes;
			} else if (ctx->nr_extents) {
				previous_end = ctx->extents[ctx->nr_extents - 1].end;
			}
			if (!ctx->size || !input->bytes ||
			    !lineage_page_aligned(input->gpa_offset) ||
			    !lineage_page_aligned(input->bytes) ||
			    !lineage_page_aligned(input->source_offset) ||
			    input->source_id >= ctx->nr_sources ||
			    input->bytes > ctx->size ||
			    input->gpa_offset > ctx->size - input->bytes ||
			    input->gpa_offset < previous_end ||
			    (i && input->gpa_offset <
				     inputs[i - 1].gpa_offset + inputs[i - 1].bytes)) {
				pr_info("ADD_EXTENTS_BATCH rejected: index=%u gpa=%llu bytes=%llu source_offset=%llu source_id=%u\n",
					i, input->gpa_offset, input->bytes,
					input->source_offset, input->source_id);
				ret = -EINVAL;
				goto batch_free_inputs;
			}
		}

		new_capacity = ctx->extent_capacity;
		while (new_capacity < ctx->nr_extents + batch.count) {
			if (new_capacity >= LINEAGE_RAM_MAX_EXTENTS / 2) {
				new_capacity = LINEAGE_RAM_MAX_EXTENTS;
				break;
			}
			new_capacity *= 2;
		}
		grown = krealloc(ctx->extents,
				 new_capacity * sizeof(*ctx->extents), GFP_KERNEL);
		if (!grown) {
			ret = -ENOMEM;
			goto batch_free_inputs;
		}
		ctx->extents = grown;
		ctx->extent_capacity = new_capacity;
		for (i = 0; i < batch.count; i++) {
			struct snapweave_extent *input = &inputs[i];
			struct lineage_extent *extent =
				&ctx->extents[ctx->nr_extents + i];

			extent->start = input->gpa_offset;
			extent->end = input->gpa_offset + input->bytes;
			extent->source_offset = input->source_offset;
			extent->source_id = input->source_id;
		}
		ctx->nr_extents += batch.count;
		pr_info("ADD_EXTENTS_BATCH complete: pid=%d ctx=%px count=%u total=%u\n",
			current->pid, ctx, batch.count, ctx->nr_extents);

batch_free_inputs:
		break;
	}
	case LINEAGE_RAM_SET_DEFAULT: {
		struct snapweave_default input = request.default_source;
		if (!ctx->size || input.source_id >= ctx->nr_sources ||
		    !lineage_page_aligned(input.source_offset)) {
			pr_info("SET_DEFAULT rejected: source_id=%u source_offset=%llu size=%llu sources=%u\n",
				input.source_id, input.source_offset, ctx->size,
				ctx->nr_sources);
			ret = -EINVAL;
			break;
		}
		ctx->default_source = input.source_id;
		ctx->default_source_offset = input.source_offset;
		ctx->has_default = true;
		pr_info("SET_DEFAULT complete: pid=%d ctx=%px source_id=%u source_offset=%llu\n",
			current->pid, ctx, ctx->default_source,
			ctx->default_source_offset);
		break;
	}
	case LINEAGE_RAM_LOAD_INDEX: {
		struct lineage_index_validation v = { .ctx = ctx };
		u64 validate_started = 0;
		u32 i;
		if (!ctx->size || ctx->nr_extents || !ctx->nr_sources ||
		    request.index.layout != (u32)READ_ONCE(lookup_btree)) {
			ret = -EINVAL;
			break;
		}
		ctx->nr_extents = request.index.count;
		if (profile_load)
			validate_started = ktime_get_ns();
		if (request.index.layout)
			ret = lineage_validate_tree(index_input, request.index.version == 2, lineage_tree_nodes(ctx->nr_extents), 0, &v);
		else
			for (i = 0; i < ctx->nr_extents && !ret; i++)
				ret = lineage_validate_slot(index_input, i, request.index.version == 2, &v);
		if (!ret && (v.count != ctx->nr_extents || (!ctx->has_default && v.end != ctx->size)))
			ret = -EINVAL;
		if (profile_load) {
			atomic64_add(ktime_get_ns() - validate_started, &profile_validate_ns);
			atomic64_inc(&profile_validate_calls);
		}
		if (ret) { ctx->nr_extents = 0; break; }
		kvfree(ctx->extents);
		ctx->extents = NULL;
		ctx->extent_capacity = 0;
		ctx->use_lookup_tree = request.index.layout;
		if (request.index.version == 2) {
			ctx->packed_keys = index_input;
			ctx->lookup_tree_nodes = lineage_tree_nodes(ctx->nr_extents);
		} else if (ctx->use_lookup_tree) {
			ctx->lookup_tree = index_input;
			ctx->lookup_tree_nodes = lineage_tree_nodes(ctx->nr_extents);
		} else {
			ctx->extents = index_input;
			ctx->extent_capacity = ctx->nr_extents;
		}
		index_input = NULL;
		ctx->prebuilt_index = true;
		break;
	}
	case LINEAGE_RAM_SEAL:
		/* This is the state-changing switch, under ctx->lock. The request
		 * decoder above must always initialize request_bytes, even on retry. */
		if (ctx->sealed)
			break;
		if (ctx->prebuilt_index) {
			ctx->sealed = true;
			atomic64_inc(&lookup_prebuilt_seals);
			if (ctx->use_lookup_tree) atomic64_inc(&lookup_tree_seals);
			else atomic64_inc(&lookup_array_seals);
			break;
		}
		if (!ctx->size || (!ctx->has_default &&
		    (!ctx->nr_extents || ctx->extents[0].start != 0 ||
	     ctx->extents[ctx->nr_extents - 1].end != ctx->size))) {
			pr_info("SEAL rejected: size=%llu extents=%u has_default=%d first_start=%llu last_end=%llu\n",
				ctx->size, ctx->nr_extents,
				ctx->has_default,
				ctx->nr_extents ? ctx->extents[0].start : 0,
				ctx->nr_extents ? ctx->extents[ctx->nr_extents - 1].end : 0);
			ret = -EINVAL;
			break;
		}
		if (READ_ONCE(lookup_btree)) {
			/* Never silently rebuild a tree on the restore path. */
			ret = -EOPNOTSUPP;
			break;
		}
		ctx->sealed = true;
		if (ctx->use_lookup_tree)
			atomic64_inc(&lookup_tree_seals);
		else
			atomic64_inc(&lookup_array_seals);
		pr_info("SEAL complete: pid=%d ctx=%px size=%llu extents=%u\n",
			current->pid, ctx, ctx->size, ctx->nr_extents);
		break;
	default:
		ret = -ENOTTY;
		break;
	}
out:
	mutex_unlock(&ctx->lock);
	if (!ret && cmd == LINEAGE_RAM_ADD_SOURCE &&
	    copy_to_user(argp, &request.source, sizeof(request.source))) {
		struct file *source_file;

		/* ioctl_lock prevents a concurrent append or seal. mmap cannot use
		 * this context yet: ADD_SOURCE only succeeds while it is unsealed.
		 */
		mutex_lock(&ctx->lock);
		ctx->nr_sources--;
		source_file = ctx->sources[ctx->nr_sources].file;
		ctx->sources[ctx->nr_sources].file = NULL;
		mutex_unlock(&ctx->lock);
		fput(source_file);
		ret = -EFAULT;
	}
out_ioctl:
	kvfree(batch_inputs);
	kvfree(index_input);
	mutex_unlock(&ctx->ioctl_lock);
	if (profile_load) {
		atomic64_add(ktime_get_ns() - load_started, &profile_load_ns);
		atomic64_inc(&profile_load_calls);
		if (ret)
			atomic64_inc(&profile_load_failures);
	}
	pr_info("ioctl exit: pid=%d comm=%s ctx=%px file=%px cmd=0x%x ret=%ld size=%llu sources=%u extents=%u sealed=%d\n",
		current->pid, current->comm, ctx, file, cmd, ret,
		ctx->size, ctx->nr_sources, ctx->nr_extents, ctx->sealed);
	return ret;
}

static const struct file_operations lineage_fops = {
	.owner = THIS_MODULE,
	.open = lineage_open,
	.release = lineage_release,
	.unlocked_ioctl = lineage_ioctl,
	.compat_ioctl = lineage_ioctl,
	.mmap = lineage_mmap,
};

static int __init lineage_init(void)
{
	int ret;

	if (enable_file_rmap && !file_rmap_available) {
		pr_err("enable_file_rmap requires the experimental patched HOST kernel\n");
		return -EOPNOTSUPP;
	}

	ret = alloc_chrdev_region(&lineage_dev, 0, 1, "snapweave");
	if (ret)
		return ret;

	cdev_init(&lineage_cdev, &lineage_fops);
	lineage_cdev.owner = THIS_MODULE;
	ret = cdev_add(&lineage_cdev, lineage_dev, 1);
	if (ret)
		goto unregister;

	lineage_class = class_create("snapweave");
	if (IS_ERR(lineage_class)) {
		ret = PTR_ERR(lineage_class);
		goto del_cdev;
	}

	if (IS_ERR(device_create(lineage_class, NULL, lineage_dev, NULL,
				 "snapweave"))) {
		ret = -ENODEV;
		goto destroy_class;
	}

	pr_info("loaded; device=/dev/snapweave");
	return 0;

destroy_class:
	class_destroy(lineage_class);
del_cdev:
	cdev_del(&lineage_cdev);
unregister:
	unregister_chrdev_region(lineage_dev, 1);
	return ret;
}

static void __exit lineage_exit(void)
{
	lineage_layout_clear(true);
	device_destroy(lineage_class, lineage_dev);
	class_destroy(lineage_class);
	cdev_del(&lineage_cdev);
	unregister_chrdev_region(lineage_dev, 1);
	pr_info("unloaded");
}

module_init(lineage_init);
module_exit(lineage_exit);

MODULE_DESCRIPTION("Experimental mixed-source private VMA for Cube snapshots");
MODULE_AUTHOR("SnapWeave contributors");
MODULE_LICENSE("GPL");
