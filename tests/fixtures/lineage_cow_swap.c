/* Exercise host-side anonymous swapout through two device VMAs.
 * Run in an empty disk-backed directory with active swap and file rmap enabled. */
#define _GNU_SOURCE
#include "snapweave_uapi.h"
#include <fcntl.h>
#include <inttypes.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/resource.h>
#include <unistd.h>

#define CHECK(x) do { if (!(x)) { fprintf(stderr, "FAIL line %d: %s\n", __LINE__, #x); exit(1); } } while (0)
enum { PAGE = 4096, PAGES = 8, TARGET = 3 };
#define PRESENT (1ULL << 63)
#define SWAPPED (1ULL << 62)
#define FILE_PAGE (1ULL << 61)
#define PFN_MASK ((1ULL << 55) - 1)

static uint64_t entry(int fd, const void *addr)
{
    uint64_t bits;
    CHECK(pread(fd, &bits, sizeof(bits), ((uintptr_t)addr / PAGE) * 8) == sizeof(bits));
    return bits;
}

static uint64_t thread_read_bytes(int fd)
{
    char buf[1024];
    ssize_t n = pread(fd, buf, sizeof(buf) - 1, 0);
    CHECK(n > 0 && (size_t)n < sizeof(buf) - 1);
    buf[n] = 0;
    const char *field = strstr(buf, "\nread_bytes:");
    uint64_t bytes;
    CHECK(field && sscanf(field, " read_bytes: %" SCNu64, &bytes) == 1);
    return bytes;
}

static int fixture(const char *path, const void *data, size_t length)
{
    int fd = open(path, O_CREAT | O_EXCL | O_WRONLY, 0600);
    CHECK(fd >= 0 && write(fd, data, length) == (ssize_t)length);
    CHECK(close(fd) == 0);
    fd = open(path, O_RDONLY);
    CHECK(fd >= 0);
    return fd;
}

/* Both VMAs hold the same sealed context. Its lifetime ends with the
 * mappings, so this check needs no process-global layout-cache eviction. */
static int configure_device(int *sources, uint32_t *keys, size_t bytes, int tree)
{
    int fd = open("/dev/snapweave", O_RDWR);
    struct snapweave_size size = {.bytes = PAGES * PAGE};
    struct snapweave_default def = {.source_id = 0};
    struct snapweave_index index = {
        .data = (uintptr_t)keys, .bytes = bytes, .count = 1, .layout = tree, .version = 2
    };

    CHECK(fd >= 0 && ioctl(fd, LINEAGE_RAM_SET_SIZE, &size) == 0);
    for (int i = 0; i < 2; i++) {
        struct snapweave_source src = {.fd = sources[i]};
        CHECK(ioctl(fd, LINEAGE_RAM_ADD_SOURCE, &src) == 0 && src.source_id == (unsigned)i);
    }
    CHECK(ioctl(fd, LINEAGE_RAM_SET_DEFAULT, &def) == 0);
    CHECK(ioctl(fd, LINEAGE_RAM_LOAD_INDEX, &index) == 0);
    CHECK(ioctl(fd, LINEAGE_RAM_SEAL) == 0);
    return fd;
}

int main(int argc, char **argv)
{
    CHECK(sysconf(_SC_PAGESIZE) == PAGE);
    unsigned char image[PAGES * PAGE], original[PAGE], marker[PAGE], disk[PAGE];
    memset(image, 0x13, sizeof(image));
    int sources[2];
    sources[0] = fixture("default", image, sizeof(image));
    for (int i = 0; i < PAGE; i++) {
        original[i] = (unsigned char)(i * 17 + 3);
        marker[i] = original[i] ^ 0xff;
    }
    memcpy(image + TARGET * PAGE, original, PAGE);
    sources[1] = fixture("source", image, sizeof(image));
    uint32_t tree[3][5] = {{TARGET, 1, TARGET, 1, 0}, {0,0,0,0,1}, {0,0,0,0,1}};
    CHECK(argc == 2 && (strcmp(argv[1], "Y") == 0 || strcmp(argv[1], "N") == 0));
    int use_tree = strcmp(argv[1], "Y") == 0;
    int device = configure_device(sources, tree[0], use_tree ? sizeof(tree) : sizeof(tree[0]), use_tree);
    int pm = open("/proc/self/pagemap", O_RDONLY);
    CHECK(pm >= 0);
    unsigned char *a = mmap(NULL, PAGES * PAGE, PROT_READ | PROT_WRITE, MAP_PRIVATE, device, 0);
    unsigned char *b = mmap(NULL, PAGES * PAGE, PROT_READ | PROT_WRITE, MAP_PRIVATE, device, 0);
    CHECK(a != MAP_FAILED && b != MAP_FAILED && close(device) == 0);
    unsigned char *writer = a + TARGET * PAGE, *reader = b + TARGET * PAGE;
    CHECK(memcmp(writer, original, PAGE) == 0 && memcmp(reader, original, PAGE) == 0);
    uint64_t file = entry(pm, reader), before = entry(pm, writer);
    CHECK((file & (PRESENT | FILE_PAGE)) == (PRESENT | FILE_PAGE));
    CHECK((file & PFN_MASK) && (before & PFN_MASK) == (file & PFN_MASK));
    memcpy(writer, marker, PAGE);
    before = entry(pm, writer);
    CHECK((before & (PRESENT | SWAPPED | FILE_PAGE)) == PRESENT);
    CHECK((before & PFN_MASK) != (file & PFN_MASK));
    int io = open("/proc/thread-self/io", O_RDONLY);
    struct rusage first, last;
    CHECK(io >= 0);
    (void)thread_read_bytes(io);
    CHECK(getrusage(RUSAGE_THREAD, &last) == 0);
    CHECK(getrusage(RUSAGE_THREAD, &first) == 0);
    uint64_t out = before;
    for (int i = 0; i < 100 && !(out & SWAPPED); i++) {
        CHECK(madvise(writer, PAGE, MADV_PAGEOUT) == 0);
        usleep(20000);
        out = entry(pm, writer);
    }
    printf("pagemap source=%016" PRIx64 " private=%016" PRIx64 " after_pageout=%016" PRIx64 "\n", file, before, out);
    if ((out & (PRESENT | SWAPPED)) != SWAPPED) {
        puts("INCONCLUSIVE: no swap entry observed");
        return 2;
    }
    unsigned char cached;
    CHECK(mincore(writer, PAGE, &cached) == 0);
    uint64_t start_bytes = thread_read_bytes(io);
    CHECK(getrusage(RUSAGE_THREAD, &first) == 0);
    unsigned char observed = *(volatile unsigned char *)writer;
    CHECK(getrusage(RUSAGE_THREAD, &last) == 0);
    uint64_t bytes = thread_read_bytes(io) - start_bytes;
    CHECK(close(io) == 0 && observed == marker[0]);
    long major = last.ru_majflt - first.ru_majflt;
    long minor = last.ru_minflt - first.ru_minflt;
    const char *result = "undetermined";
    if (bytes > 0)
        result = "block-read-during-refault";
    else if ((cached & 1) && !major && minor == 1)
        result = "swap-cache-hit";
    printf("revisit=%s resident_before=%u major=%ld minor=%ld thread_read_bytes=%" PRIu64 "\n",
           result, cached & 1, major, minor, bytes);
    CHECK(memcmp(writer, marker, PAGE) == 0);
    uint64_t in = entry(pm, writer);
    CHECK((in & (PRESENT | SWAPPED | FILE_PAGE)) == PRESENT);
    CHECK(memcmp(reader, original, PAGE) == 0);
    CHECK(pread(sources[1], disk, PAGE, TARGET * PAGE) == PAGE && memcmp(disk, original, PAGE) == 0);
    printf("pagemap after_refault=%016" PRIx64 "; private marker, peer and source verified (%d bytes each)\n", in, PAGE);
    CHECK(munmap(a, PAGES * PAGE) == 0 && munmap(b, PAGES * PAGE) == 0);
    puts("PASS: anonymous CoW swapout and refault");
    return 0;
}
