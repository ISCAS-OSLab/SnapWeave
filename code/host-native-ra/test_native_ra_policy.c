/* SPDX-License-Identifier: GPL-2.0 */
#include <assert.h>
#include <limits.h>
#include <stdio.h>
#include "lineage_ra_policy.h"

int main(void)
{
	unsigned long index, size, ahead, lower, upper;
	unsigned long start, nr, look;

	for (index = 0; index < 16; index++)
	for (size = 1; size < 16; size++)
	for (ahead = 0; ahead <= size + 2; ahead++)
	for (lower = 0; lower < 20; lower++)
	for (upper = lower + 1; upper < 24; upper++) {
		unsigned long lo = index > lower ? index : lower;
		unsigned long hi = index + size < upper ? index + size : upper;
		unsigned long mark = index + size - ahead;
		nr = size;
		look = ahead;
		if (lo >= hi) {
			assert(!lineage_ra_clip_window(index, lower, upper, &start, &nr, &look));
			continue;
		}
		assert(lineage_ra_clip_window(index, lower, upper, &start, &nr, &look));
		assert(start == lo && start + nr == hi);
		if (lower <= index && upper >= index + size)
			assert(start == index && nr == size && look == ahead);
		else
			assert(look == (ahead <= size && mark >= lo && mark < hi ? hi - mark : 0));
	}
	nr = 10; look = 2;
	assert(lineage_ra_clip_window(ULONG_MAX - 5, ULONG_MAX - 4,
		ULONG_MAX, &start, &nr, &look));
	assert(start == ULONG_MAX - 4 && nr == 4);
	puts("PASS: native range intersection, absolute async marker, unchanged interior, overflow");
	return 0;
}
