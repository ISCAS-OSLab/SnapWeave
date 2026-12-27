// SPDX-License-Identifier: GPL-2.0
/* Real kernel-interface smoke probe, not a test of experiment scripts.
 * Uses only newly created, immediately unlinked local regular source files.
 */
#define _GNU_SOURCE
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/resource.h>
#include <sys/wait.h>
#include <unistd.h>
#include "lineage_batch_mmap.h"

enum { NR = 64, PAGE = 4096 };
_Static_assert(sizeof(struct lineage_batch_mmap) == 80, "batch ABI size");
_Static_assert(sizeof(struct lineage_batch_run) == 32, "run ABI size");
_Static_assert(LINEAGE_BATCH_MMAP == 0xc0504c40UL, "VMM ioctl number");

static void *reserve(void)
{
	void *p = mmap(NULL, NR * PAGE, PROT_READ | PROT_WRITE,
		      MAP_PRIVATE | MAP_ANONYMOUS | MAP_NORESERVE, -1, 0);
	assert(p != MAP_FAILED);
	return p;
}

static struct lineage_batch_mmap request(void *base,
		struct lineage_batch_source *sources, struct lineage_batch_run *runs)
{
	return (struct lineage_batch_mmap) {
		.version = 1, .nr_sources = 2, .nr_runs = NR,
		.sources = (uintptr_t)sources, .runs = (uintptr_t)runs,
		.base = (uintptr_t)base, .length = NR * PAGE,
	};
}

static void check_child(pid_t pid)
{
	int status;
	assert(waitpid(pid, &status, 0) == pid);
	assert(WIFEXITED(status) && WEXITSTATUS(status) == 0);
}

int main(int argc, char **argv)
{
	struct lineage_batch_source sources[2] = {0};
	struct lineage_batch_run runs[NR] = {0};
	struct lineage_batch_mmap req;
	unsigned char page[PAGE], bits[NR], byte;
	unsigned char *a, *b;
	char name[4096];
	int device, i, source, pipes[2];
	pid_t child;

	if (argc != 2 || sysconf(_SC_PAGESIZE) != PAGE) {
		fprintf(stderr, "Usage: %s LOCAL_SOURCE_DIRECTORY (4KiB pages)\n", argv[0]);
		return 2;
	}
	device = open("/dev/lineage_batch_mmap", O_RDWR | O_CLOEXEC);
	if (device < 0) {
		perror("open /dev/lineage_batch_mmap; boot batch kernel first");
		return 1;
	}
	for (source = 0; source < 2; source++) {
		assert(snprintf(name, sizeof(name), "%s/batch-probe-XXXXXX", argv[1]) < (int)sizeof(name));
		sources[source].fd = mkstemp(name);
		assert(sources[source].fd >= 0);
		assert(unlink(name) == 0);
		for (i = 0; i < NR; i++) {
			memset(page, 1 + i + source * NR, PAGE);
			assert(pwrite(sources[source].fd, page, PAGE, i * PAGE) == PAGE);
		}
	}
	for (i = 0; i < NR; i++)
		runs[i] = (struct lineage_batch_run) {
			.offset = i * PAGE, .length = PAGE, .file_offset = i * PAGE,
			.source = i % 2,
		};
	a = reserve();
	req = request(a, sources, runs);
	/* Invalid complete-cover input must leave the reservation untouched. */
	a[0] = 123;
	runs[NR - 1].length += PAGE;
	assert(ioctl(device, LINEAGE_BATCH_MMAP, &req) == -1 && errno == EINVAL);
	assert(a[0] == 123);
	runs[NR - 1].length = PAGE;
	req = request(a, sources, runs);
	assert(ioctl(device, LINEAGE_BATCH_MMAP, &req) == 0 && req.mapped_runs == NR);
	printf("batch: runs=%" PRIu64 " validate_ns=%" PRIu64 " lock_wait_ns=%" PRIu64 " map_ns=%" PRIu64 "\n",
	       (uint64_t)req.mapped_runs, (uint64_t)req.validate_ns,
	       (uint64_t)req.lock_wait_ns, (uint64_t)req.map_ns);
	b = reserve();
	for (i = 0; i < NR; i++)
		assert(mmap(b + i * PAGE, PAGE, PROT_READ | PROT_WRITE,
			    MAP_PRIVATE | MAP_FIXED | MAP_NORESERVE,
			    sources[i % 2].fd, i * PAGE) == b + i * PAGE);
	for (i = 0; i < NR; i++) {
		assert(!memcmp(a + i * PAGE, b + i * PAGE, PAGE));
		assert(a[i * PAGE] == 1 + i + (i % 2) * NR);
	}
	/* Fork exercises ordinary private file CoW after native batch setup. */
	assert(pipe(pipes) == 0);
	child = fork();
	assert(child >= 0);
	if (!child) {
		close(pipes[1]);
		assert(read(pipes[0], &byte, 1) == 1);
		assert(a[0] == 1 && b[0] == 1);
		_exit(0);
	}
	close(pipes[0]);
	a[0] = 222;
	assert(b[0] == 1);
	assert(pread(sources[0].fd, &byte, 1, 0) == 1 && byte == 1);
	assert(write(pipes[1], "x", 1) == 1);
	close(pipes[1]);
	check_child(child);
	/* Force failure AFTER some do_mmap calls, without global fault injection
	 * or changing vm.max_map_count. Only the child changes its own RLIMIT_AS.
	 */
	child = fork();
	assert(child >= 0);
	if (!child) {
		struct rlimit original, limited;
		unsigned long vm_pages;
		FILE *statm;
		unsigned char *c = reserve();
		req = request(c, sources, runs);
		statm = fopen("/proc/self/statm", "r");
		assert(statm && fscanf(statm, "%lu", &vm_pages) == 1);
		fclose(statm);
		assert(getrlimit(RLIMIT_AS, &original) == 0);
		limited = original;
		limited.rlim_cur = (vm_pages - NR + 8) * PAGE;
		assert(setrlimit(RLIMIT_AS, &limited) == 0);
		errno = 0;
		int ret = ioctl(device, LINEAGE_BATCH_MMAP, &req);
		int error = errno;
		assert(setrlimit(RLIMIT_AS, &original) == 0);
		assert(ret == -1 && error == ENOMEM && req.mapped_runs > 0 && req.mapped_runs < NR);
		for (i = 0; i < NR; i++) {
			errno = 0;
			assert(mincore(c + i * PAGE, PAGE, bits) == -1 && errno == ENOMEM);
		}
		_exit(0);
	}
	check_child(child);
	assert(munmap(a, NR * PAGE) == 0 && munmap(b, NR * PAGE) == 0);
	close(sources[0].fd);
	close(sources[1].fd);
	close(device);
	puts("PASS: batch/legacy content equality, private CoW, input rejection, partial-failure rollback and unmap");
	return 0;
}
