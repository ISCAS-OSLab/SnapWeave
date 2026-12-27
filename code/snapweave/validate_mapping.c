// SPDX-License-Identifier: GPL-2.0
/* Compare mixed-source private mappings with ordinary file VMAs.
 * No module parameter changes, global cache drops, or mount operations. */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <pthread.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/socket.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>
#include "snapweave_uapi.h"
#include "lineage_lookup.h"

#define PAGE 4096UL
#define COUNT 16UL
#define LENGTH (COUNT * PAGE)
static bool lineage;
static bool fixed_rmap;
static bool shared_test_tree;
static unsigned failures;

static void fatal(const char *message)
{
    perror(message);
    exit(2);
}

static void pattern(unsigned char *page, unsigned index, bool second)
{
    memset(page, (second ? 128 : 32) + index % 64, PAGE);
    uint64_t identity = (second ? UINT64_C(0xbb000000) : UINT64_C(0xaa000000)) + index;
    memcpy(page, &identity, sizeof(identity));
}

static int source(const char *directory, const char *name, size_t pages)
{
    char path[4096];
    unsigned char page[PAGE];
    if (snprintf(path, sizeof(path), "%s/%s", directory, name) >= (int)sizeof(path))
        fatal("source path too long");
    int fd = open(path, O_CREAT | O_EXCL | O_RDWR, 0600);
    if (fd < 0) fatal("create source");
    for (size_t i = 0; i < pages; ++i) {
        pattern(page, i, name[0] == 'b');
        if (write(fd, page, PAGE) != PAGE) fatal("write source");
    }
    if (fsync(fd)) fatal("fsync source");
    close(fd);
    fd = open(path, O_RDONLY);
    if (fd < 0 || unlink(path)) fatal("open/unlink owned source");
    return fd;
}

static int configured_device(int first, int second, size_t length, bool mixed,
    size_t overlay_start, size_t overlay_offset, size_t overlay_length)
{
        struct snapweave_size size = {.bytes = length};
        struct snapweave_source a = {.fd = first}, b = {.fd = second};
        struct snapweave_default default_source = {.source_offset = 0};
        struct snapweave_extent overlay = {
            .gpa_offset = overlay_start, .bytes = overlay_length, .source_offset = overlay_offset,
        };
        int device = open("/dev/snapweave", O_RDWR);
        if (device < 0) fatal("open /dev/snapweave");
        if (ioctl(device, LINEAGE_RAM_SET_SIZE, &size) ||
            ioctl(device, LINEAGE_RAM_ADD_SOURCE, &a)) fatal("configure source");
        default_source.source_id = a.source_id;
        if (ioctl(device, LINEAGE_RAM_SET_DEFAULT, &default_source)) fatal("set default");
        if (mixed) {
            if (ioctl(device, LINEAGE_RAM_ADD_SOURCE, &b)) fatal("add second source");
            overlay.source_id = b.source_id;
            if (shared_test_tree) {
            struct lineage_lookup_node node = {.keys = {
                {.start = overlay_start, .end = overlay_start + overlay_length,
                 .source_offset = overlay_offset, .source_id = b.source_id},
                {.sorted_index = 1}, {.sorted_index = 1},
            }};
            struct snapweave_index ix = {.data = (uintptr_t)&node, .bytes = sizeof(node),
                                           .count = 1, .layout = 1, .version = 1};
            if (ioctl(device, LINEAGE_RAM_LOAD_INDEX, &ix)) fatal("load shared test tree");
        } else if (ioctl(device, LINEAGE_RAM_ADD_EXTENT, &overlay)) fatal("add overlay");
        }
        if (ioctl(device, LINEAGE_RAM_SEAL)) fatal("seal");
        return device;
}

static unsigned char *map_layout(int first, int second, size_t length, bool mixed,
    size_t overlay_start, size_t overlay_offset, size_t overlay_length)
{
    unsigned char *p;
    if (lineage) {
        int device = configured_device(first, second, length, mixed,
            overlay_start, overlay_offset, overlay_length);
        p = mmap(NULL, length, PROT_READ | PROT_WRITE, MAP_PRIVATE, device, 0);
        close(device);
    } else {
        p = mmap(NULL, length, PROT_READ | PROT_WRITE, MAP_PRIVATE, first, 0);
        if (p != MAP_FAILED && mixed &&
            mmap(p + overlay_start, overlay_length, PROT_READ | PROT_WRITE,
                 MAP_PRIVATE | MAP_FIXED, second, overlay_offset) == MAP_FAILED)
            fatal("map ordinary overlay");
    }
    if (p == MAP_FAILED) fatal("mmap");
    return p;
}

static unsigned char *map_source(int first, int second, size_t length, bool mixed)
{
    return map_layout(first, second, length, mixed, 4 * PAGE, 12 * PAGE, 4 * PAGE);
}

static int verify(unsigned char *p, unsigned start, unsigned end, bool mixed)
{
    unsigned char expected[PAGE];
    for (unsigned i = start; i < end; ++i) {
        bool second = mixed && i >= 4 && i < 8;
        pattern(expected, second ? i + 8 : i, second);
        if (memcmp(p + i * PAGE, expected, PAGE)) return (int)i;
    }
    return -1;
}

static void check(const char *name, int bad_page)
{
    printf("{\"test\":\"%s\",\"pass\":%s,\"bad_page\":%d}\n",
           name, bad_page < 0 ? "true" : "false", bad_page);
    fflush(stdout);
    failures += bad_page >= 0;
}

static uint64_t entry_for(void *address)
{
    uint64_t entry;
    int fd = open("/proc/self/pagemap", O_RDONLY);
    if (fd < 0 || pread(fd, &entry, sizeof(entry),
        ((uintptr_t)address / PAGE) * sizeof(entry)) != sizeof(entry)) fatal("pagemap");
    close(fd);
    return entry;
}

static size_t present_pages(void *p, size_t pages)
{
    uint64_t entries[1024];
    size_t present = 0;
    int fd = open("/proc/self/pagemap", O_RDONLY);
    if (fd < 0) fatal("open pagemap");
    for (size_t base = 0; base < pages; base += 1024) {
        size_t count = pages - base < 1024 ? pages - base : 1024;
        off_t offset = ((uintptr_t)p / PAGE + base) * sizeof(uint64_t);
        if (pread(fd, entries, count * sizeof(uint64_t), offset) !=
            (ssize_t)(count * sizeof(uint64_t))) fatal("read pagemap");
        for (size_t i = 0; i < count; ++i) present += entries[i] >> 63;
    }
    close(fd);
    return present;
}

static size_t cached_pages(int fd, size_t bytes)
{
    size_t pages = bytes / PAGE, count = 0;
    unsigned char *vector = calloc(pages, 1);
    void *view = mmap(NULL, bytes, PROT_READ, MAP_PRIVATE, fd, 0);
    if (!vector || view == MAP_FAILED) fatal("source residency view");
    if (mincore(view, bytes, vector)) fatal("mincore source");
    for (size_t i = 0; i < pages; ++i) count += vector[i] & 1;
    munmap(view, bytes);
    free(vector);
    return count;
}

static unsigned overlapping_vmas(void *address, size_t bytes)
{
    FILE *maps = fopen("/proc/self/maps", "r");
    char line[8192];
    unsigned count = 0;
    if (!maps) fatal("open own maps");
    while (fgets(line, sizeof(line), maps)) {
        unsigned long start, end;
        if (sscanf(line, "%lx-%lx", &start, &end) == 2 &&
            start < (uintptr_t)address + bytes && end > (uintptr_t)address)
            count++;
    }
    fclose(maps);
    return count;
}

static int writable_reopen(int fd, int flags)
{
    char path[80];
    snprintf(path, sizeof(path), "/proc/self/fd/%d", fd);
    return open(path, flags);
}

static void source_guard_tests(const char *directory)
{
    int a = source(directory, "a-guard", COUNT);
    int b = source(directory, "b-guard", COUNT);
    int writer = writable_reopen(b, O_RDWR);
    if (writer < 0) fatal("open preexisting writer");
    int device = configured_device(a, b, LENGTH, true, 4 * PAGE, 12 * PAGE, 4 * PAGE);
    errno = 0;
    void *p = mmap(NULL, LENGTH, PROT_READ | PROT_WRITE, MAP_PRIVATE, device, 0);
    check("guard_existing_writer_rejected", p == MAP_FAILED && errno == ETXTBSY ? -1 : 0);
    if (p != MAP_FAILED) { munmap(p, LENGTH); fatal("writer protection absent"); }
    /* A was prepared before B failed: its write-denial reference must roll back. */
    int reopened = writable_reopen(a, O_RDWR);
    check("guard_failed_registration_releases_prior_source", reopened >= 0 ? -1 : 0);
    if (reopened >= 0) close(reopened);
    void *writable_view = mmap(NULL, LENGTH, PROT_READ | PROT_WRITE, MAP_SHARED, writer, 0);
    if (writable_view == MAP_FAILED) fatal("existing shared writer mmap");
    close(writer);
    errno = 0;
    p = mmap(NULL, LENGTH, PROT_READ | PROT_WRITE, MAP_PRIVATE, device, 0);
    check("guard_existing_shared_writer_rejected", p == MAP_FAILED && errno == ETXTBSY ? -1 : 0);
    if (p != MAP_FAILED) { munmap(p, LENGTH); fatal("shared writer protection absent"); }
    munmap(writable_view, LENGTH);
    p = mmap(NULL, LENGTH, PROT_READ | PROT_WRITE, MAP_PRIVATE, device, 0);
    if (p == MAP_FAILED) fatal("retry after writer closes");
    close(device);
    unsigned char *peer = map_source(a, b, LENGTH, true);
    errno = 0;
    reopened = writable_reopen(a, O_RDWR);
    check("guard_new_writer_rejected", reopened < 0 && errno == ETXTBSY ? -1 : 0);
    if (reopened >= 0) close(reopened);
    errno = 0;
    reopened = writable_reopen(b, O_WRONLY | O_TRUNC);
    check("guard_truncate_open_rejected", reopened < 0 && errno == ETXTBSY ? -1 : 0);
    if (reopened >= 0) { close(reopened); fatal("truncate unexpectedly allowed"); }
    munmap(p, LENGTH);
    errno = 0;
    reopened = writable_reopen(a, O_RDWR);
    check("guard_peer_keeps_write_exclusion", reopened < 0 && errno == ETXTBSY ? -1 : 0);
    if (reopened >= 0) close(reopened);
    check("guard_peer_contents_intact", verify(peer, 0, COUNT, true));
    munmap(peer, LENGTH);
    reopened = writable_reopen(a, O_RDWR);
    check("guard_last_unmap_releases_write_exclusion", reopened >= 0 ? -1 : 0);
    if (reopened >= 0) close(reopened);
    close(a);
    close(b);
}

static void ioctl_copy_tests(const char *directory)
{
    int a = source(directory, "a-ioctl", COUNT);
    int device = open("/dev/snapweave", O_RDWR);
    if (device < 0) fatal("open ioctl-test device");
    errno = 0;
    int rc = ioctl(device, LINEAGE_RAM_SET_SIZE, (void *)1);
    check("ioctl_bad_input_efault", rc == -1 && errno == EFAULT ? -1 : 0);
    struct snapweave_size size = {.bytes = LENGTH};
    if (ioctl(device, LINEAGE_RAM_SET_SIZE, &size)) fatal("ioctl size after EFAULT");
    struct snapweave_source *readonly = mmap(NULL, PAGE, PROT_READ | PROT_WRITE,
        MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (readonly == MAP_FAILED) fatal("ioctl readonly result page");
    *readonly = (struct snapweave_source){.fd = a};
    if (mprotect(readonly, PAGE, PROT_READ)) fatal("protect ioctl result page");
    errno = 0;
    rc = ioctl(device, LINEAGE_RAM_ADD_SOURCE, readonly);
    check("ioctl_readable_input_unwritable_output_efault", rc == -1 && errno == EFAULT ? -1 : 0);
    munmap(readonly, PAGE);
    struct snapweave_source source_input = {.fd = a, .source_id = UINT32_MAX};
    if (ioctl(device, LINEAGE_RAM_ADD_SOURCE, &source_input)) fatal("source after copyout rollback");
    check("ioctl_copyout_failure_rolls_back_source_id", source_input.source_id == 0 ? -1 : 0);
    struct snapweave_extent_batch batch = {.count = 1, .extents = 1};
    errno = 0;
    rc = ioctl(device, LINEAGE_RAM_ADD_EXTENTS_BATCH, &batch);
    check("ioctl_bad_nested_batch_pointer_efault", rc == -1 && errno == EFAULT ? -1 : 0);
    struct snapweave_default default_source = {.source_id = source_input.source_id};
    if (ioctl(device, LINEAGE_RAM_SET_DEFAULT, &default_source) ||
        ioctl(device, LINEAGE_RAM_SEAL)) fatal("seal after invalid ioctl input");
    unsigned char *p = mmap(NULL, LENGTH, PROT_READ | PROT_WRITE, MAP_PRIVATE, device, 0);
    if (p == MAP_FAILED) fatal("mmap after ioctl failures");
    check("ioctl_failures_preserve_mappable_context", verify(p, 0, COUNT, false));
    munmap(p, LENGTH);
    close(device);
    close(a);
}

static void semantic_tests(const char *directory)
{
    int a = source(directory, "a-semantic", COUNT);
    int b = source(directory, "b-semantic", COUNT);
    unsigned char expected[PAGE], actual[PAGE];
    unsigned char *left = map_source(a, b, LENGTH, true);
    unsigned char *right = map_source(a, b, LENGTH, true);
    if (lineage)
        check("single_real_lineage_vma", overlapping_vmas(left, LENGTH) == 1 ? -1 : 0);
    check("mixed_sources_nonidentity_offsets", verify(left, 0, COUNT, true));
    check("peer_initial_contents", verify(right, 0, COUNT, true));
    uint64_t pfn_mask = (UINT64_C(1) << 55) - 1;
    uint64_t left_pfn = entry_for(left) & pfn_mask;
    uint64_t right_pfn = entry_for(right) & pfn_mask;
    if (left_pfn && right_pfn) check("shared_pfn_before_write", left_pfn == right_pfn ? -1 : 0);
    else printf("{\"test\":\"shared_pfn_before_write\",\"status\":\"SKIP_PFN_REDACTED\"}\n");
    left[0] = 254;
    pattern(expected, 0, false);
    if (pread(a, actual, PAGE, 0) != PAGE) fatal("read immutable source");
    check("cow_source_and_peer_unchanged", memcmp(actual, expected, PAGE) ||
          memcmp(right, expected, PAGE) || left[0] != 254 ? 0 : -1);
    if (left_pfn && right_pfn) check("private_pfn_after_write",
        (entry_for(left) & pfn_mask) != (entry_for(right) & pfn_mask) ? -1 : 0);
    if (madvise(left, LENGTH, MADV_DONTNEED)) fatal("discard private pages");
    check("discard_refault_restores_backing", verify(left, 0, COUNT, true));
    munmap(left, LENGTH);
    munmap(right, LENGTH);

    /* A single source page appears twice in one real mixed-source VMA. */
    left = map_layout(a, a, LENGTH, true, 8 * PAGE, 0, 4 * PAGE);
    int alias_bad = -1;
    for (unsigned i = 0; i < COUNT; ++i) {
        pattern(expected, i >= 8 && i < 12 ? i - 8 : i, false);
        if (memcmp(left + i * PAGE, expected, PAGE)) alias_bad = (int)i;
    }
    check("same_file_nonidentity_alias_contents", alias_bad);
    uint64_t first_alias_pfn = entry_for(left) & pfn_mask;
    uint64_t second_alias_pfn = entry_for(left + 8 * PAGE) & pfn_mask;
    if (first_alias_pfn && second_alias_pfn)
        check("same_file_alias_same_pfn", first_alias_pfn == second_alias_pfn ? -1 : 8);
    else printf("{\"test\":\"same_file_alias_same_pfn\",\"status\":\"SKIP_PFN_REDACTED\"}\n");
    left[8 * PAGE] = 254;
    pattern(expected, 0, false);
    check("same_file_alias_cow_isolation", !memcmp(left, expected, PAGE) &&
        left[8 * PAGE] == 254 ? -1 : 8);
    if (madvise(left, LENGTH, MADV_DONTNEED)) fatal("discard aliases");
    alias_bad = -1;
    for (unsigned i = 0; i < COUNT; ++i) {
        pattern(expected, i >= 8 && i < 12 ? i - 8 : i, false);
        if (memcmp(left + i * PAGE, expected, PAGE)) alias_bad = (int)i;
    }
    check("same_file_alias_discard_refault", alias_bad);
    munmap(left, LENGTH);

    /* First operation on this mapping is a write, including an overlay page. */
    left = map_source(a, b, LENGTH, true);
    left[5 * PAGE] = 253;
    pattern(expected, 13, true);
    if (pread(b, actual, PAGE, 13 * PAGE) != PAGE) fatal("read overlay source");
    check("write_first_fault_is_private", left[5 * PAGE] == 253 &&
          !memcmp(actual, expected, PAGE) ? -1 : 5);
    munmap(left, LENGTH);

    if (!fixed_rmap) {
    /* Unlike the old teardown test, split before first touch. */
    left = map_source(a, b, LENGTH, false);
    if (mprotect(left + 8 * PAGE, 8 * PAGE, PROT_READ)) fatal("split before fault");
    check("split_before_first_fault", verify(left, 8, COUNT, false));
    munmap(left, LENGTH);

    left = map_source(a, b, LENGTH, false);
    (void)verify(left, 0, COUNT, false);
    if (mprotect(left + 8 * PAGE, 8 * PAGE, PROT_READ) ||
        madvise(left + 8 * PAGE, 8 * PAGE, MADV_DONTNEED)) fatal("split/refault");
    check("split_then_discard_refault", verify(left, 8, COUNT, false));
    munmap(left, LENGTH);

    /* Split inside a translated overlay, then test both sides of its end.
     * This exercises fault-around clipping and nonidentity source offsets. */
    left = map_source(a, b, LENGTH, true);
    if (mprotect(left + 6 * PAGE, 6 * PAGE, PROT_READ)) fatal("split mixed overlay");
    check("split_inside_overlay_before_fault", verify(left, 0, COUNT, true));
    if (madvise(left + 6 * PAGE, 6 * PAGE, MADV_DONTNEED)) fatal("discard split overlay");
    check("split_inside_overlay_discard_refault", verify(left, 0, COUNT, true));
    munmap(left, LENGTH);

    /* Removing the head also advances the remaining VMA's logical origin. */
    left = map_source(a, b, LENGTH, true);
    if (munmap(left, 6 * PAGE)) fatal("unmap head");
    check("unmap_head_refault", verify(left, 6, COUNT, true));
    munmap(left + 6 * PAGE, LENGTH - 6 * PAGE);
    } else {
        /* The first Host-kernel rmap API explicitly forbids VMA mutation.
         * Rejections must leave the entire original mapping usable. */
        left = map_source(a, b, LENGTH, true);
        errno = 0;
        int rc = mprotect(left + 6 * PAGE, 6 * PAGE, PROT_READ);
        check("fixed_rmap_rejects_split_mprotect", rc == -1 && errno == EOPNOTSUPP ? -1 : 6);
        errno = 0;
        rc = mprotect(left, LENGTH, PROT_READ);
        check("fixed_rmap_rejects_full_mprotect", rc == -1 && errno == EOPNOTSUPP ? -1 : 0);
        errno = 0;
        rc = munmap(left, 6 * PAGE);
        check("fixed_rmap_rejects_partial_unmap", rc == -1 && errno == EOPNOTSUPP ? -1 : 0);
        errno = 0;
        rc = madvise(left, LENGTH, MADV_DOFORK);
        check("fixed_rmap_rejects_dofork", rc == -1 &&
            (errno == EOPNOTSUPP || errno == EINVAL) ? -1 : 0);
        void *target = mmap(NULL, LENGTH, PROT_NONE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
        if (target == MAP_FAILED) fatal("reserve mremap target");
        errno = 0;
        void *moved = mremap(left, LENGTH, LENGTH, MREMAP_MAYMOVE | MREMAP_FIXED, target);
        check("fixed_rmap_rejects_mremap", moved == MAP_FAILED && errno == EOPNOTSUPP ? -1 : 0);
        if (moved != MAP_FAILED) fatal("unexpected successful fixed-VMA move");
        munmap(target, LENGTH);
        check("fixed_rmap_rejected_operations_preserve_contents", verify(left, 0, COUNT, true));
        munmap(left, LENGTH);
    }

    left = map_source(a, b, LENGTH, true);
    close(a);
    close(b);
    check("closed_unlinked_sources_remain_alive", verify(left, 0, COUNT, true));
    munmap(left, LENGTH);
    if (lineage) ioctl_copy_tests(directory);
    if (fixed_rmap) source_guard_tests(directory);
}

static uint64_t read_number(const char *path)
{
    uint64_t result = 0;
    FILE *file = fopen(path, "r");
    if (!file || fscanf(file, "%" SCNu64, &result) != 1) fatal("read cgroup current");
    fclose(file);
    return result;
}

/* Two immutable inodes, alternating runs; B offsets run backwards so this
 * exercises nonidentity rmap, not merely identity-offset file aliases. */
static double monotonic_seconds(void)
{
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts)) fatal("clock_gettime");
    return ts.tv_sec + ts.tv_nsec / 1e9;
}

static void fragmented_reclaim_test(const char *directory, const char *reclaim_path, size_t mib)
{
    size_t bytes = mib * 1024 * 1024, pages = bytes / PAGE;
    const char *runs_env = getenv("LINEAGE_TEST_FRAGMENT_RUNS");
    const char *rounds_env = getenv("LINEAGE_TEST_RECLAIM_ROUNDS");
    char *end;
    unsigned long runs = runs_env ? strtoul(runs_env, &end, 10) : 2048;
    if ((runs_env && *end) || runs < 2 || runs > 32768 || runs > pages || pages % runs || runs % 2)
        fatal("invalid fragment runs");
    unsigned long rounds = rounds_env ? strtoul(rounds_env, &end, 10) : 10;
    if ((rounds_env && *end) || rounds < 1 || rounds > 100) fatal("invalid reclaim rounds");
    size_t chunk = bytes / runs;
    int a = source(directory, "a-fragments", pages);
    int b = source(directory, "b-fragments", pages);
    unsigned char *p;
    double mapping_start = monotonic_seconds();
    if (lineage) {
        int device = open("/dev/snapweave", O_RDWR);
        struct snapweave_size size = {.bytes = bytes};
        struct snapweave_source sa = {.fd = a}, sb = {.fd = b};
        if (device < 0 || ioctl(device, LINEAGE_RAM_SET_SIZE, &size) ||
            ioctl(device, LINEAGE_RAM_ADD_SOURCE, &sa) ||
            ioctl(device, LINEAGE_RAM_ADD_SOURCE, &sb)) fatal("fragment sources");
        struct snapweave_default def = {.source_id = sa.source_id};
        struct snapweave_extent *ext = calloc(runs / 2, sizeof(*ext));
        if (!ext) fatal("fragment extents");
        for (size_t r = 1; r < runs; r += 2)
            ext[r / 2] = (struct snapweave_extent){.gpa_offset = r * chunk,
                .bytes = chunk, .source_offset = (runs - 1 - r) * chunk, .source_id = sb.source_id};
        struct snapweave_extent_batch batch = {.extents = (uintptr_t)ext, .count = runs / 2};
        if (ioctl(device, LINEAGE_RAM_SET_DEFAULT, &def) ||
            ioctl(device, LINEAGE_RAM_ADD_EXTENTS_BATCH, &batch) ||
            ioctl(device, LINEAGE_RAM_SEAL)) fatal("fragment routing");
        free(ext);
        p = mmap(NULL, bytes, PROT_READ | PROT_WRITE, MAP_PRIVATE, device, 0);
        close(device);
    } else {
        p = mmap(NULL, bytes, PROT_READ | PROT_WRITE, MAP_PRIVATE, a, 0);
        if (p == MAP_FAILED) fatal("fragment base mmap");
        for (size_t r = 1; r < runs; r += 2)
            if (mmap(p + r * chunk, chunk, PROT_READ | PROT_WRITE,
                     MAP_PRIVATE | MAP_FIXED, b, (runs - 1 - r) * chunk) == MAP_FAILED)
                fatal("fragment overlay mmap");
    }
    if (p == MAP_FAILED) fatal("fragment mmap");
    double mapping_seconds = monotonic_seconds() - mapping_start;
    unsigned vmas = overlapping_vmas(p, bytes);
    check("fragmented_mapping_shape", lineage ? (vmas == 1 ? -1 : 0) : (vmas == runs ? -1 : 0));
    printf("{\"test\":\"fragmented_setup\",\"runs\":%lu,\"vmas\":%u,\"mapping_seconds\":%.9f}\n",
           runs, vmas, mapping_seconds);
    unsigned char expected[PAGE];
    for (unsigned long round = 0; round < rounds; ++round) {
        double round_start = monotonic_seconds();
        int bad = -1;
        for (size_t i = 0; i < pages; ++i) {
            size_t r = i * PAGE / chunk;
            bool second = r & 1;
            size_t offset = second ? (runs - 1 - r) * (chunk / PAGE) + i % (chunk / PAGE) : i;
            pattern(expected, offset, second);
            if (memcmp(p + i * PAGE, expected, PAGE)) { bad = i; break; }
        }
        if (bad >= 0) { check("fragmented_refault_content", bad); break; }
        /* CoW one page of each run, then discard/refault without changing
         * source bytes. Recheck every byte on the next round and at the end. */
        for (size_t r = 0; r < runs; ++r) p[r * chunk] ^= 1;
        if (madvise(p, bytes, MADV_DONTNEED)) fatal("fragment discard private pages");
        for (size_t i = 0; i < pages; ++i) {
            size_t r = i * PAGE / chunk;
            bool second = r & 1;
            size_t offset = second ? (runs - 1 - r) * (chunk / PAGE) + i % (chunk / PAGE) : i;
            pattern(expected, offset, second);
            if (memcmp(p + i * PAGE, expected, PAGE)) { bad = i; break; }
        }
        size_t before = present_pages(p, pages), after = before;
        for (unsigned attempt = 0; attempt < 5 && after >= (pages + 1) / 2; ++attempt) {
            int fd = open(reclaim_path, O_WRONLY);
            char request[64];
            int length = snprintf(request, sizeof(request), "%zu", bytes * 2);
            if (fd < 0) fatal("fragment reclaim open");
            if (write(fd, request, length) != length && errno != EAGAIN) fatal("fragment reclaim");
            close(fd);
            usleep(100000);
            after = present_pages(p, pages);
        }
        bool pass = bad < 0 && before == pages && after < (pages + 1) / 2;
        printf("{\"test\":\"fragmented_reclaim_round\",\"round\":%lu,\"runs\":%lu,"
               "\"vmas\":%u,\"pages\":%zu,\"present_before\":%zu,\"present_after\":%zu,"
               "\"round_seconds\":%.9f,\"pass\":%s}\n",
               round + 1, runs, vmas, pages, before, after, monotonic_seconds() - round_start,
               pass ? "true" : "false");
        fflush(stdout);
        if (!pass) { failures++; break; }
    }
    /* Final full refault check after the last reclaim. */
    int bad = -1;
    for (size_t i = 0; i < pages; ++i) {
        size_t r = i * PAGE / chunk;
        bool second = r & 1;
        size_t offset = second ? (runs - 1 - r) * (chunk / PAGE) + i % (chunk / PAGE) : i;
        pattern(expected, offset, second);
        if (memcmp(p + i * PAGE, expected, PAGE)) { bad = i; break; }
    }
    check("fragmented_final_refault_content", bad);
    if (munmap(p, bytes)) fatal("fragment unmap");
    close(a);
    close(b);
}

static int shared_index(const char *directory)
{
    char path[4096];
    struct lineage_lookup_node node = {.keys = {
        {.start = 4 * PAGE, .end = 8 * PAGE, .source_offset = 12 * PAGE,
         .source_id = 1},
        {.sorted_index = 1}, {.sorted_index = 1},
    }};
    if (snprintf(path, sizeof(path), "%s/shared-index", directory) >= (int)sizeof(path))
        fatal("shared index path");
    int fd = open(path, O_CREAT | O_EXCL | O_WRONLY, 0600);
    if (fd < 0 || write(fd, &node, sizeof(node)) != sizeof(node) || close(fd))
        fatal("write shared index");
    fd = open(path, O_RDONLY);
    if (fd < 0 || unlink(path)) fatal("open shared index");
    return fd;
}

static unsigned char *map_cached_layout(int a, int b, int index, size_t bytes)
{
    int32_t sources[] = {a, b};
    struct snapweave_layout layout = {
        .bytes = bytes, .sources = (uintptr_t)sources, .index_fd = index,
        .index_bytes = sizeof(struct lineage_lookup_node),
        .nr_sources = 2, .count = 1, .layout = 1, .version = 1,
    };
    int device = open("/dev/snapweave", O_RDWR);
    if (device < 0 || ioctl(device, LINEAGE_RAM_ACQUIRE_LAYOUT, &layout))
        fatal("acquire cached layout");
    unsigned char *p = mmap(NULL, bytes, PROT_READ | PROT_WRITE, MAP_PRIVATE, device, 0);
    close(device);
    if (p == MAP_FAILED) fatal("map cached layout");
    return p;
}

/* All children open independent device contexts over the same source files.
 * Keep every VMA live until the parent has observed all registrations. */
static void multiprocess_shared_layout_test(int a, int b, const char *directory)
{
    enum { children = 8 };
    int ready[2], release[2], status;
    pid_t pids[children];
    int index = shared_test_tree ? shared_index(directory) : -1;
    char tokens[children] = {0};
    if (pipe(ready) || pipe(release)) fatal("shared layout pipes");
    for (unsigned i = 0; i < children; i++) {
        pids[i] = fork();
        if (pids[i] < 0) fatal("shared layout fork");
        if (!pids[i]) {
            close(ready[0]);
            close(release[1]);
            unsigned char *p = index >= 0 ? map_cached_layout(a, b, index, LENGTH) :
                map_source(a, b, LENGTH, true);
            if (verify(p, 0, COUNT, true) >= 0) _exit(1);
            p[0] = 200 + i;
            if (write(ready[1], tokens, 1) != 1) _exit(1);
            close(ready[1]);
            if (read(release[0], tokens, 1) != 1 || p[0] != 200 + i ||
                munmap(p, LENGTH)) _exit(1);
            _exit(0);
        }
    }
    close(ready[1]);
    close(release[0]);
    for (unsigned i = 0; i < children; i++)
        if (read(ready[0], tokens, 1) != 1) fatal("shared layout child setup");
    if (write(release[1], tokens, children) != children) fatal("release shared views");
    close(ready[0]);
    close(release[1]);
    int bad = -1;
    for (unsigned i = 0; i < children; i++) {
        if (waitpid(pids[i], &status, 0) != pids[i]) fatal("wait for shared view");
        if (!WIFEXITED(status) || WEXITSTATUS(status)) bad = i;
    }
    if (index >= 0) close(index);
    check("shared_layout_concurrent_processes", bad);
}

/* Several live VMAs share an ordered layout, while a second layout uses
 * the same files and run lengths with a different source offset. */
static void shared_layout_reclaim_test(const char *directory, const char *reclaim_path,
                                       size_t mib)
{
    enum { copies = 4 };
    if (lineage) {
        FILE *policy = fopen("/sys/module/snapweave/parameters/lookup_btree", "r");
        if (!policy) fatal("read lookup policy");
        shared_test_tree = fgetc(policy) == 'Y';
        fclose(policy);
    }
    size_t bytes = mib * 1024 * 1024, pages = bytes / PAGE;
    int a = source(directory, "a-shared", pages);
    int b = source(directory, "b-shared", COUNT);
    unsigned char *views[copies + 1], expected[PAGE];
    for (unsigned v = 0; v <= copies; v++)
        views[v] = map_layout(a, b, bytes, true, 4 * PAGE,
                              (v == copies ? 8 : 12) * PAGE, 4 * PAGE);
    if (munmap(views[0], bytes)) fatal("unmap first shared view");
    for (unsigned v = 1; v <= copies; v++) {
        for (size_t i = 0; i < pages; i++) {
            bool overlay = i >= 4 && i < 8;
            pattern(expected, overlay ? i + (v == copies ? 4 : 8) : i, overlay);
            if (memcmp(views[v] + i * PAGE, expected, PAGE)) fatal("initial view content");
        }
    }
    views[1][0] = 254;
    int fd = open(reclaim_path, O_WRONLY);
    char request[64];
    int len = snprintf(request, sizeof(request), "%zu", 2 * bytes);
    if (fd < 0) fatal("open shared reclaim");
    for (unsigned attempt = 0; attempt < 5; attempt++) {
        if (write(fd, request, len) != len && errno != EAGAIN) fatal("shared reclaim");
        usleep(100000);
    }
    close(fd);
    for (unsigned v = 1; v <= copies; v++) {
        check("shared_layout_ptes_reclaimed",
              present_pages(views[v], pages) < pages / 2 ? -1 : 0);
        int bad = -1;
        for (size_t i = 0; i < pages; i++) {
            bool overlay = i >= 4 && i < 8;
            pattern(expected, overlay ? i + (v == copies ? 4 : 8) : i, overlay);
            if (v == 1 && i == 0) expected[0] = 254;
            if (memcmp(views[v] + i * PAGE, expected, PAGE)) { bad = i; break; }
        }
        check("shared_layout_refault_and_cow", bad);
        if (munmap(views[v], bytes)) fatal("unmap shared view");
    }
    multiprocess_shared_layout_test(a, b, directory);
    fd = writable_reopen(b, O_RDWR);
    check("shared_layout_last_unlink_releases_writer", fd >= 0 ? -1 : 0);
    if (fd >= 0) close(fd);
    close(b);
    close(a);
}

static void reclaim_test(const char *directory, const char *reclaim_path, size_t mib)
{
    size_t bytes = mib * 1024 * 1024, pages = bytes / PAGE;
    const char *layout = getenv("LINEAGE_TEST_LAYOUT");
    if (!layout) layout = "plain";
    if (!strcmp(layout, "shared")) {
        shared_layout_reclaim_test(directory, reclaim_path, mib);
        return;
    }
    if (!strcmp(layout, "fragmented")) {
        fragmented_reclaim_test(directory, reclaim_path, mib);
        return;
    }
    bool mixed = !strcmp(layout, "mixed"), alias = !strcmp(layout, "alias");
    if (!mixed && !alias && strcmp(layout, "plain")) fatal("unknown reclaim layout");
    int a = source(directory, "a-reclaim", pages);
    int b = mixed ? source(directory, "b-reclaim", COUNT) : -1;
    int error = posix_fadvise(a, 0, bytes, POSIX_FADV_DONTNEED);
    if (error) { errno = error; fatal("evict unmapped owned source"); }
    unsigned char *p = alias ? map_layout(a, a, bytes, true, 8 * PAGE, 0, 4 * PAGE) :
        map_source(a, b, bytes, mixed);
    volatile uint64_t sum = 0;
    for (size_t i = 0; i < pages; ++i) sum += p[i * PAGE];
    size_t before = present_pages(p, pages);
    size_t cached_before = cached_pages(a, bytes);
    char current_path[4096];
    if (snprintf(current_path, sizeof(current_path), "%.*s/memory.current",
        (int)(strlen(reclaim_path) - strlen("/memory.reclaim")), reclaim_path) >= (int)sizeof(current_path))
        fatal("cgroup path");
    uint64_t current_before = read_number(current_path);
    unsigned eagain = 0;
    for (unsigned i = 0; i < 5; ++i) {
        char request[64];
        int fd = open(reclaim_path, O_WRONLY);
        if (fd < 0) fatal("open owned memory.reclaim");
        int len = snprintf(request, sizeof(request), "%zu", bytes);
        if (write(fd, request, len) != len) {
            if (errno == EAGAIN) eagain++;
            else fatal("memory.reclaim");
        }
        close(fd);
        usleep(100000);
    }
    size_t after = present_pages(p, pages);
    size_t cached_after = cached_pages(a, bytes);
    uint64_t current_after = read_number(current_path);
    unsigned char expected[PAGE];
    int mismatch = -1;
    for (size_t i = 0; i < pages; ++i) {
        bool second = mixed && i >= 4 && i < 8;
        unsigned index = second ? i + 8 : alias && i >= 8 && i < 12 ? i - 8 : i;
        pattern(expected, index, second);
        if (memcmp(p + i * PAGE, expected, PAGE)) { mismatch = i; break; }
    }
    printf("{\"test\":\"mapped_file_reclaim\",\"layout\":\"%s\",\"pages\":%zu,"
           "\"present_before\":%zu,\"present_after\":%zu,"
           "\"source_cached_before\":%zu,\"source_cached_after\":%zu,"
           "\"current_before\":%" PRIu64 ",\"current_after\":%" PRIu64 ","
           "\"eagain_count\":%u,\"refault_content_pass\":%s,\"checksum\":%" PRIu64 "}\n",
           layout, pages, before, after, cached_before, cached_after, current_before, current_after, eagain,
           mismatch < 0 ? "true" : "false", sum);
    failures += mismatch >= 0;
    munmap(p, bytes);
    close(a);
    if (b >= 0) close(b);
}

struct stress_state {
    const char *reclaim_path;
    atomic_bool stop;
    atomic_uint requests;
    atomic_uint errors;
};

static void *stress_reclaimer(void *argument)
{
    struct stress_state *state = argument;
    while (!atomic_load(&state->stop)) {
        int fd = open(state->reclaim_path, O_WRONLY);
        if (fd < 0) { atomic_fetch_add(&state->errors, 1); break; }
        if (write(fd, "1048576", 7) != 7 && errno != EAGAIN)
            atomic_fetch_add(&state->errors, 1);
        close(fd);
        atomic_fetch_add(&state->requests, 1);
        usleep(10000);
    }
    return NULL;
}

static void concurrent_test(const char *directory, const char *reclaim_path, unsigned cycles)
{
    const size_t bytes = 8 * 1024 * 1024, pages = bytes / PAGE;
    int a = source(directory, "a-concurrent", pages);
    int b = source(directory, "b-concurrent", pages);
    struct stress_state state = {.reclaim_path = reclaim_path};
    pthread_t reclaimer;
    if (pthread_create(&reclaimer, NULL, stress_reclaimer, &state)) fatal("pthread_create");
    unsigned errors = 0;
    unsigned char expected[PAGE];
    for (unsigned cycle = 0; cycle < cycles; ++cycle) {
        bool alias = cycle & 1;
        unsigned char *p = alias ? map_layout(a, a, bytes, true, 8 * PAGE, 0, 4 * PAGE) :
            map_source(a, b, bytes, true);
        /* The reclaimer can remove PTEs while these reads fault/refault.
         * Destroy only after this thread has stopped accessing its own VMA;
         * racing a stale userspace pointer with munmap would test an app bug.
         */
        for (size_t i = 0; i < pages; ++i) {
            bool second = !alias && i >= 4 && i < 8;
            unsigned index = second ? i + 8 : alias && i >= 8 && i < 12 ? i - 8 : i;
            pattern(expected, index, second);
            if (memcmp(p + i * PAGE, expected, PAGE)) errors++;
        }
        p[0] = 254;
        pattern(expected, 0, false);
        unsigned char actual[PAGE];
        if (pread(a, actual, PAGE, 0) != PAGE || memcmp(actual, expected, PAGE)) errors++;
        if (madvise(p, bytes, MADV_DONTNEED)) fatal("stress DONTNEED");
        if (memcmp(p, expected, PAGE)) errors++;
        if (munmap(p, bytes)) fatal("stress whole unmap");
    }
    atomic_store(&state.stop, true);
    if (pthread_join(reclaimer, NULL)) fatal("pthread_join");
    unsigned requests = atomic_load(&state.requests);
    errors += atomic_load(&state.errors);
    printf("{\"test\":\"concurrent_fault_unmap_reclaim\",\"cycles\":%u,"
           "\"reclaim_requests\":%u,\"errors\":%u,\"pass\":%s}\n",
           cycles, requests, errors, !errors && requests ? "true" : "false");
    failures += errors != 0 || !requests;
    close(a);
    close(b);
}

/* Independent mm structs allow the incoming mmap and old munmap to overlap.
 * Every cycle drains all registrations before the next initial mapping. */
static void shared_handoff_test(const char *directory, const char *reclaim_path,
                                unsigned cycles, bool cached)
{
    const size_t bytes = 1024 * 1024;
    int a = source(directory, "a-handoff", bytes / PAGE);
    int b = source(directory, "b-handoff", COUNT);
    int index = cached ? shared_index(directory) : -1;
    int sockets[2], status;
    char ready = 'r', reply;
    if (socketpair(AF_UNIX, SOCK_STREAM, 0, sockets)) fatal("handoff socketpair");
    pid_t peer = fork();
    if (peer < 0) fatal("handoff fork");
    if (!peer) {
        close(sockets[0]);
        for (unsigned cycle = 0; cycle < cycles; cycle++) {
            if (read(sockets[1], &reply, 1) != 1) _exit(1);
            if (cycle % 3 == 1) usleep(500);
            unsigned char *p = cached ? map_cached_layout(a, b, index, bytes) :
                map_source(a, b, bytes, true);
            if (verify(p, 0, bytes / PAGE, true) >= 0) _exit(2);
            p[0] = 255;
            if (madvise(p, bytes, MADV_DONTNEED) ||
                verify(p, 0, COUNT, true) >= 0 || munmap(p, bytes)) _exit(3);
            if (write(sockets[1], &ready, 1) != 1) _exit(4);
        }
        _exit(0);
    }

    close(sockets[1]);
    struct stress_state state = {.reclaim_path = reclaim_path};
    pthread_t reclaimer;
    if (pthread_create(&reclaimer, NULL, stress_reclaimer, &state)) fatal("handoff reclaimer");
    unsigned completed = 0;
    for (; completed < cycles; completed++) {
        unsigned char *p = cached ? map_cached_layout(a, b, index, bytes) :
            map_source(a, b, bytes, true);
        if (verify(p, 0, bytes / PAGE, true) >= 0) fatal("initial handoff content");
        p[0] = 254;
        if (write(sockets[0], &ready, 1) != 1) fatal("release handoff peer");
        if (completed % 3 == 0) usleep(500);
        if (p[0] != 254 || munmap(p, bytes)) fatal("retire handoff VMA");
        if (read(sockets[0], &reply, 1) != 1) break;
    }
    close(sockets[0]);
    if (waitpid(peer, &status, 0) != peer) fatal("wait for handoff peer");
    atomic_store(&state.stop, true);
    if (pthread_join(reclaimer, NULL)) fatal("join handoff reclaimer");
    unsigned requests = atomic_load(&state.requests);
    int writer = writable_reopen(a, O_RDWR);
    bool pass = completed == cycles && WIFEXITED(status) && !WEXITSTATUS(status) &&
        requests && !atomic_load(&state.errors) && writer >= 0;
    printf("{\"test\":\"last_vma_handoff_during_reclaim\",\"cached\":%s,"
           "\"cycles\":%u,\"completed\":%u,\"reclaim_requests\":%u,"
           "\"peer_wait_status\":%d,\"write_guard_released\":%s,\"pass\":%s}\n",
           cached ? "true" : "false", cycles, completed, requests, status,
           writer >= 0 ? "true" : "false", pass ? "true" : "false");
    failures += !pass;
    if (writer >= 0) close(writer);
    if (index >= 0) close(index);
    close(b);
    close(a);
}

int main(int argc, char **argv)
{
    if (argc != 3 && argc != 5) {
        fprintf(stderr, "usage: %s ordinary|lineage DIRECTORY [MEMORY_RECLAIM_PATH MiB]\n", argv[0]);
        return 2;
    }
    if (strcmp(argv[1], "ordinary") && strcmp(argv[1], "lineage")) return 2;
    if (sysconf(_SC_PAGESIZE) != PAGE) return 2;
    lineage = !strcmp(argv[1], "lineage");
    if (lineage) {
        FILE *policy = fopen("/sys/module/snapweave/parameters/enable_file_rmap", "r");
        if (policy) {
            fixed_rmap = fgetc(policy) == 'Y';
            fclose(policy);
        }
    }
    if (argc == 3) semantic_tests(argv[2]);
    else {
        char *end;
        unsigned long mib = strtoul(argv[4], &end, 10);
        if (*end || mib < 8 || mib > 256) return 2;
        reclaim_test(argv[2], argv[3], mib);
        const char *stress = getenv("LINEAGE_TEST_STRESS_CYCLES");
        if (stress && *stress) {
            unsigned long cycles = strtoul(stress, &end, 10);
            if (*end || cycles > 1000) return 2;
            const char *layout = getenv("LINEAGE_TEST_LAYOUT");
            if (cycles && layout && !strcmp(layout, "shared")) {
                shared_handoff_test(argv[2], argv[3], cycles, false);
                if (lineage && shared_test_tree)
                    shared_handoff_test(argv[2], argv[3], cycles, true);
            } else if (cycles) {
                concurrent_test(argv[2], argv[3], cycles);
            }
        }
    }
    return failures ? 1 : 0;
}
