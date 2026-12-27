/* SPDX-License-Identifier: GPL-2.0 */
#include <assert.h>
#include <limits.h>
#include <stdio.h>
#include "lineage_ra_window.h"

int main(void)
{
	struct lineage_ra_window w;
	unsigned long start, end, index, pages;

	for (start = 0; start < 20; start++)
		for (end = start + 1; end <= 30; end++)
			for (index = start; index < end; index++)
				for (pages = 1; pages <= 64; pages++) {
					w = lineage_clip_ra(index, start, end, 32, pages);
					assert(w.count && w.count <= pages);
					assert(w.start >= start && w.start <= index);
					assert(w.start + w.count <= end);
					assert(w.start + w.count > index);
				}
	w = lineage_clip_ra(13057, 13057, 13060, 100000, 32);
	assert(w.start == 13057 && w.count == 3);
	w = lineage_clip_ra(15, 10, 100, 16, 32);
	assert(w.start == 10 && w.count == 6);
	w = lineage_clip_ra(ULONG_MAX - 2, ULONG_MAX - 5, ULONG_MAX,
			    ULONG_MAX, 32);
	assert(w.start == ULONG_MAX - 5 && w.count == 5);
	assert(!lineage_clip_ra(5, 6, 10, 10, 32).count);
	assert(!lineage_clip_ra(10, 6, 10, 10, 32).count);
	assert(!lineage_clip_ra(6, 6, 10, 10, 0).count);
	puts("PASS: clipped read-around includes demand page, respects run/EOF, no overflow");
	return 0;
}
