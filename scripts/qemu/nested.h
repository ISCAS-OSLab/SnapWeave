// SPDX-License-Identifier: GPL-2.0
/* Included by the device test only for the isolated QEMU guest. */
#include <linux/kvm.h>

#define CHECK(x)                                                                         \
	do {                                                                             \
		if ((x) < 0)                                                             \
			die(#x);                                                         \
	} while (0)
struct guest {
	int vm, vcpu, run_size;
	struct kvm_run *run;
	unsigned char *code;
};
static struct guest create(int k, void *mem)
{
	struct guest g;
	CHECK(g.vm = ioctl(k, KVM_CREATE_VM, 0));
	CHECK(ioctl(g.vm, KVM_SET_TSS_ADDR, 0xfffbd000UL));
	g.code =
	    mmap(NULL, PAGE, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
	if (g.code == MAP_FAILED)
		die("code mmap");
	struct kvm_userspace_memory_region r = {.slot = 0,
						.guest_phys_addr = 0,
						.memory_size = PAGE,
						.userspace_addr = (uintptr_t)g.code};
	CHECK(ioctl(g.vm, KVM_SET_USER_MEMORY_REGION, &r));
	r.slot = 1;
	r.guest_phys_addr = 0x1000;
	r.memory_size = RAM_BYTES;
	r.userspace_addr = (uintptr_t)mem;
	CHECK(ioctl(g.vm, KVM_SET_USER_MEMORY_REGION, &r));
	CHECK(g.vcpu = ioctl(g.vm, KVM_CREATE_VCPU, 0));
	CHECK(g.run_size = ioctl(k, KVM_GET_VCPU_MMAP_SIZE, 0));
	g.run = mmap(NULL, g.run_size, PROT_READ | PROT_WRITE, MAP_SHARED, g.vcpu, 0);
	if (g.run == MAP_FAILED)
		die("vcpu mmap");
	struct kvm_sregs s;
	CHECK(ioctl(g.vcpu, KVM_GET_SREGS, &s));
	s.cs.base = 0;
	s.cs.selector = 0;
	CHECK(ioctl(g.vcpu, KVM_SET_SREGS, &s));
	return g;
}
static void destroy_guest(struct guest guest)
{
	CHECK(munmap(guest.run, guest.run_size));
	CHECK(close(guest.vcpu));
	CHECK(close(guest.vm));
	CHECK(munmap(guest.code, PAGE));
}
static int run(struct guest g, int write_z)
{
	/* Real-mode guest: optionally store 'Z', then read both pages into AL and AH. */
	unsigned char code[] = {0xc6, 0x06, 0,	  0x10, 'Z',  0xa0, 0,
				0x10, 0x8a, 0x26, 0,	0x20, 0xf4};
	memcpy(g.code, code, sizeof(code));
	struct kvm_regs regs = {.rip = write_z ? 0 : 5, .rflags = 2};
	CHECK(ioctl(g.vcpu, KVM_SET_REGS, &regs));
	CHECK(ioctl(g.vcpu, KVM_RUN, 0));
	if (g.run->exit_reason != KVM_EXIT_HLT) {
		printf("unexpected exit %u\n", g.run->exit_reason);
		exit(1);
	}
	CHECK(ioctl(g.vcpu, KVM_GET_REGS, &regs));
	return regs.rax;
}
static void test_nested_guests(int base, int delta)
{
	int k = open("/dev/kvm", O_RDWR);
	CHECK(k);

	unsigned char *a = make_sparse_mapping(base, delta),
		      *b = make_single_run_mapping(base);
	struct guest g = create(k, a), h = create(k, b);
	int x = run(g, 0), y = run(h, 0);
	uint64_t before = pfn_for(a), other = pfn_for(b);
	printf("Guest reads: %c%c %c%c, PFNs %lu %lu\n", x & 255, x >> 8, y & 255, y >> 8,
	       before, other);
	if (x != 0x4341 || y != 0x4241 || !before || before != other)
		exit(EXIT_FAILURE);
	x = run(g, 1);
	y = run(h, 0);
	printf("After guest write: %c%c %c%c, PFNs %lu %lu\n", x & 255, x >> 8, y & 255,
	       y >> 8, pfn_for(a), pfn_for(b));
	char c;
	if (x != 0x435a || y != 0x4241 || !pfn_for(a) || pfn_for(a) == before ||
	    pfn_for(b) != other || pread(base, &c, 1, 0) != 1 || c != 'A')
		exit(EXIT_FAILURE);
	destroy_guest(g);
	destroy_guest(h);
	CHECK(munmap(a, RAM_BYTES));
	CHECK(munmap(b, RAM_BYTES));
	CHECK(close(k));
	puts("PASS: two nested KVM guests shared an inherited frame and isolated a guest "
	     "write");
}

#undef CHECK
