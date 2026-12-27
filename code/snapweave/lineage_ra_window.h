/* SPDX-License-Identifier: GPL-2.0 */
#ifndef LINEAGE_RA_WINDOW_H
#define LINEAGE_RA_WINDOW_H

/* Half-open source-page interval. No kernel state, also tested in userspace. */
struct lineage_ra_window {
	unsigned long start;
	unsigned long count;
};

static inline struct lineage_ra_window
lineage_clip_ra(unsigned long index, unsigned long run_start,
		unsigned long run_end, unsigned long file_pages,
		unsigned long window_pages)
{
	struct lineage_ra_window result = { 0, 0 };
	unsigned long end = run_end < file_pages ? run_end : file_pages;
	unsigned long start;

	if (!window_pages || index < run_start || index >= end)
		return result;
	/* Same centered starting point as normal mmap read-around, then clip.
	 * Subtract rather than add to avoid overflow near ULONG_MAX. */
	start = index > window_pages / 2 ? index - window_pages / 2 : 0;
	if (start < run_start)
		start = run_start;
	result.start = start;
	result.count = end - start < window_pages ? end - start : window_pages;
	return result;
}
#endif
