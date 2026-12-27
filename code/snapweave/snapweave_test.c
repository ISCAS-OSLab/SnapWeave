// SPDX-License-Identifier: GPL-2.0
/* A root-run smoke test for SnapWeave's source-PFN and private-CoW contract. */
#define _GNU_SOURCE

#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <unistd.h>

#include "snapweave_uapi.h"
#include "lineage_lookup.h"

#define PAGE 4096UL
#define RAM_BYTES (2 * PAGE)

static void die(const char *what)
{
	perror(what);
	exit(EXIT_FAILURE);
}

static int make_source(const char *path, char first, char second)
{
	char page[PAGE];
	int fd;

	fd = open(path, O_CREAT | O_TRUNC | O_RDWR, 0600);
	if (fd < 0)
		die(path);
	memset(page, first, sizeof(page));
	if (pwrite(fd, page, sizeof(page), 0) != sizeof(page))
		die("pwrite first page");
	memset(page, second, sizeof(page));
	if (pwrite(fd, page, sizeof(page), PAGE) != sizeof(page))
		die("pwrite second page");
	if (fsync(fd))
		die("fsync");
	close(fd);
	fd = open(path, O_RDONLY);
	if (fd < 0)
		die(path);
	return fd;
}

static uint64_t pfn_for(void *address)
{
	uint64_t entry;
	uint64_t index = (uintptr_t)address / PAGE;
	int fd = open("/proc/self/pagemap", O_RDONLY);

	if (fd < 0)
		die("open pagemap");
	if (pread(fd, &entry, sizeof(entry), index * sizeof(entry)) != sizeof(entry))
		die("read pagemap");
	close(fd);
	if (!(entry & (1ULL << 63))) {
		fprintf(stderr, "page %p is not present\n", address);
		exit(EXIT_FAILURE);
	}
	return entry & ((1ULL << 55) - 1);
}

static int page_present(void *address)
{
	uint64_t entry;
	uint64_t index = (uintptr_t)address / PAGE;
	int fd = open("/proc/self/pagemap", O_RDONLY);

	if (fd < 0)
		die("open pagemap for presence");
	if (pread(fd, &entry, sizeof(entry), index * sizeof(entry)) != sizeof(entry))
		die("read pagemap for presence");
	close(fd);
	return !!(entry & (1ULL << 63));
}

static int parameter_enabled(const char *name)
{
	char path[128], value;
	int fd;

	snprintf(path, sizeof(path), "/sys/module/snapweave/parameters/%s", name);
	fd = open(path, O_RDONLY);
	if (fd < 0 || read(fd, &value, 1) != 1)
		die(path);
	close(fd);
	return value == 'Y' || value == '1';
}

static void evict_source_cache(int fd, const char *name)
{
	int ret;

	/* Exercise filemap_fault()'s I/O path, not only its resident-folio fast
	 * path.  This specifically catches leaked per-VMA read references when a
	 * delegated fault tries to drop its fault lock before blocking. */
	ret = posix_fadvise(fd, 0, 0, POSIX_FADV_DONTNEED);
	if (ret) {
		errno = ret;
		die(name);
	}
}

/* The two-page fixtures fit in a single four-way lookup node. */
static int load_tree(int device, const struct snapweave_extent *runs, unsigned count)
{
	struct lineage_extent keys[LINEAGE_TREE_KEYS] = {0};
	struct lineage_lookup_node node = {0};
	struct snapweave_index index = {
		.data = (uintptr_t)&node, .bytes = count ? sizeof(node) : 0,
		.count = count, .layout = 1, .version = 1,
	};

	if (!parameter_enabled("lookup_btree"))
		return 0;
	if (count > LINEAGE_TREE_KEYS)
		abort();
	for (unsigned i = 0; i < count; i++) {
		keys[i].start = runs[i].gpa_offset;
		keys[i].end = runs[i].gpa_offset + runs[i].bytes;
		keys[i].source_offset = runs[i].source_offset;
		keys[i].source_id = runs[i].source_id;
	}
	lineage_tree_build(&node, keys, count);
	if (ioctl(device, LINEAGE_RAM_LOAD_INDEX, &index))
		die("LINEAGE_RAM_LOAD_INDEX");
	return 1;
}

static void configure_mapping(int device, int base, int delta,
			      int second_page_from_delta)
{
	struct snapweave_size size = { .bytes = RAM_BYTES };
	struct snapweave_source base_source = { .fd = base };
	struct snapweave_source delta_source = { .fd = delta };
	struct snapweave_extent first = {
		.gpa_offset = 0,
		.bytes = PAGE,
		.source_offset = 0,
	};
	struct snapweave_extent second = {
		.gpa_offset = PAGE,
		.bytes = PAGE,
		.source_offset = PAGE,
	};
	struct snapweave_extent extents[2];
	struct snapweave_extent_batch batch;

	if (ioctl(device, LINEAGE_RAM_SET_SIZE, &size))
		die("LINEAGE_RAM_SET_SIZE");
	if (ioctl(device, LINEAGE_RAM_ADD_SOURCE, &base_source))
		die("LINEAGE_RAM_ADD_SOURCE(base)");
	if (ioctl(device, LINEAGE_RAM_ADD_SOURCE, &delta_source))
		die("LINEAGE_RAM_ADD_SOURCE(delta)");

	first.source_id = base_source.source_id;
	second.source_id = second_page_from_delta ? delta_source.source_id : base_source.source_id;
	extents[0] = first;
	extents[1] = second;
	batch.extents = (uintptr_t)extents;
	batch.count = 2;
	batch.reserved = 0;
	if (!load_tree(device, extents, batch.count) &&
	    ioctl(device, LINEAGE_RAM_ADD_EXTENTS_BATCH, &batch))
		die("LINEAGE_RAM_ADD_EXTENTS_BATCH");
	if (ioctl(device, LINEAGE_RAM_SEAL))
		die("LINEAGE_RAM_SEAL");
}

static unsigned char *make_mapping(int base, int delta, int second_page_from_delta)
{
	int device = open("/dev/snapweave", O_RDWR);
	void *mapping;

	if (device < 0)
		die("open /dev/snapweave");
	configure_mapping(device, base, delta, second_page_from_delta);
	mapping = mmap(NULL, RAM_BYTES, PROT_READ | PROT_WRITE,
		       MAP_PRIVATE, device, 0);
	if (mapping == MAP_FAILED)
		die("mmap snapweave");
	close(device);
	return mapping;
}

static unsigned char *make_sparse_mapping(int base, int delta)
{
	struct snapweave_size size = { .bytes = RAM_BYTES };
	struct snapweave_source base_source = { .fd = base };
	struct snapweave_source delta_source = { .fd = delta };
	struct snapweave_default default_source = {
		.source_offset = 0,
	};
	struct snapweave_extent overlay = {
		.gpa_offset = PAGE,
		.bytes = PAGE,
		.source_offset = PAGE,
	};
	int device = open("/dev/snapweave", O_RDWR);
	void *mapping;

	if (device < 0)
		die("open /dev/snapweave sparse");
	if (ioctl(device, LINEAGE_RAM_SET_SIZE, &size))
		die("sparse LINEAGE_RAM_SET_SIZE");
	if (ioctl(device, LINEAGE_RAM_ADD_SOURCE, &base_source))
		die("sparse LINEAGE_RAM_ADD_SOURCE(base)");
	if (ioctl(device, LINEAGE_RAM_ADD_SOURCE, &delta_source))
		die("sparse LINEAGE_RAM_ADD_SOURCE(delta)");
	default_source.source_id = base_source.source_id;
	overlay.source_id = delta_source.source_id;
	if (ioctl(device, LINEAGE_RAM_SET_DEFAULT, &default_source))
		die("LINEAGE_RAM_SET_DEFAULT");
	if (!load_tree(device, &overlay, 1) &&
	    ioctl(device, LINEAGE_RAM_ADD_EXTENT, &overlay))
		die("sparse LINEAGE_RAM_ADD_EXTENT");
	if (ioctl(device, LINEAGE_RAM_SEAL))
		die("sparse LINEAGE_RAM_SEAL");
	mapping = mmap(NULL, RAM_BYTES, PROT_READ | PROT_WRITE,
		       MAP_PRIVATE, device, 0);
	if (mapping == MAP_FAILED)
		die("mmap sparse snapweave");
	close(device);
	return mapping;
}

static unsigned char *make_single_run_mapping(int base)
{
	struct snapweave_size size = { .bytes = RAM_BYTES };
	struct snapweave_source source = { .fd = base };
	struct snapweave_default default_source = {
		.source_offset = 0,
	};
	int device = open("/dev/snapweave", O_RDWR);
	void *mapping;

	if (device < 0)
		die("open /dev/snapweave single run");
	if (ioctl(device, LINEAGE_RAM_SET_SIZE, &size))
		die("single run LINEAGE_RAM_SET_SIZE");
	if (ioctl(device, LINEAGE_RAM_ADD_SOURCE, &source))
		die("single run LINEAGE_RAM_ADD_SOURCE");
	default_source.source_id = source.source_id;
	if (ioctl(device, LINEAGE_RAM_SET_DEFAULT, &default_source))
		die("single run LINEAGE_RAM_SET_DEFAULT");
	load_tree(device, NULL, 0);
	if (ioctl(device, LINEAGE_RAM_SEAL))
		die("single run LINEAGE_RAM_SEAL");
	mapping = mmap(NULL, RAM_BYTES, PROT_READ | PROT_WRITE,
		       MAP_PRIVATE, device, 0);
	if (mapping == MAP_FAILED)
		die("mmap single-run snapweave");
	close(device);
	return mapping;
}

#ifdef SNAPWEAVE_TEST_KVM
#include "nested.h"
#endif

int main(void)
{
	char base_path[] = "/tmp/lineage-ram-base-XXXXXX";
	char delta_path[] = "/tmp/lineage-ram-delta-XXXXXX";
	int base = mkstemp(base_path);
	int delta = mkstemp(delta_path);
	unsigned char *left;
	unsigned char *right;
	unsigned char *sparse;
	unsigned char *single_run;
	unsigned char *split;
	uint64_t shared_before;
	uint64_t left_after_write;
	uint64_t right_after_write;
	char check;
	int expect_map_pages;

	if (base < 0 || delta < 0)
		die("mkstemp");
	close(base);
	close(delta);
	base = make_source(base_path, 'A', 'B');
	delta = make_source(delta_path, 'X', 'C');

	left = make_mapping(base, delta, 1);
	right = make_mapping(base, delta, 0);
	sparse = make_sparse_mapping(base, delta);
	single_run = make_single_run_mapping(base);
	split = make_single_run_mapping(base);
	expect_map_pages = parameter_enabled("enable_map_pages");

	/* All source writes were fsync'ed, so DONTNEED can make the first access
	 * take the cold filemap path which used to leak the live VMA read lock. */
	evict_source_cache(base, "posix_fadvise base");
	evict_source_cache(delta, "posix_fadvise delta");

	if (left[0] != 'A' || right[0] != 'A' || sparse[0] != 'A') {
		fprintf(stderr, "first-page source selection failed\n");
		return EXIT_FAILURE;
	}
	if (expect_map_pages && page_present(sparse + PAGE)) {
		fprintf(stderr,
			"fault-around crossed sparse default/overlay boundary\n");
		return EXIT_FAILURE;
	}
	if (pread(base, &check, 1, PAGE) != 1 || check != 'B')
		die("warm next page");
	if (single_run[0] != 'A') {
		fprintf(stderr, "single-run first-page source selection failed\n");
		return EXIT_FAILURE;
	}
	if (expect_map_pages && !page_present(single_run + PAGE)) {
		fprintf(stderr,
			"fault-around did not map cached page in the same source run\n");
		return EXIT_FAILURE;
	}
	if (left[PAGE] != 'C' || right[PAGE] != 'B' || sparse[PAGE] != 'C' ||
	    single_run[PAGE] != 'B' || split[0] != 'A' || split[PAGE] != 'B') {
		fprintf(stderr, "source selection failed: left=[%c,%c] right=[%c,%c] sparse=[%c,%c]\n",
			left[0], left[PAGE], right[0], right[PAGE], sparse[0], sparse[PAGE]);
		return EXIT_FAILURE;
	}

	shared_before = pfn_for(left);
	if (!shared_before || shared_before != pfn_for(right)) {
		fprintf(stderr, "base page did not share a PFN: left=%" PRIu64 " right=%" PRIu64 "\n",
			shared_before, pfn_for(right));
		return EXIT_FAILURE;
	}
	if (shared_before != pfn_for(sparse)) {
		fprintf(stderr, "sparse default page did not share a PFN: base=%" PRIu64
			" sparse=%" PRIu64 "\n", shared_before, pfn_for(sparse));
		return EXIT_FAILURE;
	}

	left[0] = 'Z';
	if (pread(base, &check, 1, 0) != 1)
		die("pread base after private write");
	left_after_write = pfn_for(left);
	right_after_write = pfn_for(right);
	if (check != 'A' || right[0] != 'A' || left_after_write == right_after_write) {
		fprintf(stderr,
			"private CoW failed: source=%c right=%c left_pfn=%" PRIu64
			" right_pfn=%" PRIu64 "\n",
			check, right[0], left_after_write, right_after_write);
		return EXIT_FAILURE;
	}

	printf("PASS: source selection works; inherited B0 page shared PFN=%" PRIu64
	       "; write produced private PFN=%" PRIu64 "\n",
	       shared_before, left_after_write);

	/* Reverse-mapped VMAs are fixed. A rejected split must leave them intact. */
	if (parameter_enabled("enable_file_rmap")) {
		if (!mprotect(split + PAGE, PAGE, PROT_READ) || errno != EOPNOTSUPP)
			die("expected fixed VMA");
		if (split[0] != 'A' || split[PAGE] != 'B')
			die("fixed VMA after rejected split");
		if (munmap(split, RAM_BYTES))
			die("munmap fixed mapping");
	} else {
		if (mprotect(split + PAGE, PAGE, PROT_READ))
			die("mprotect split mapping");
		if (munmap(split, PAGE) || munmap(split + PAGE, PAGE))
			die("munmap split mapping");
	}

	munmap(left, RAM_BYTES);
	munmap(right, RAM_BYTES);
	munmap(sparse, RAM_BYTES);
	munmap(single_run, RAM_BYTES);
#ifdef SNAPWEAVE_TEST_KVM
	if (getenv("SNAPWEAVE_NESTED"))
		test_nested_guests(base, delta);
#endif
	close(base);
	close(delta);
	unlink(base_path);
	unlink(delta_path);
	return EXIT_SUCCESS;
}
