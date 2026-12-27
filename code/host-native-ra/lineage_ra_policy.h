/* SPDX-License-Identifier: GPL-2.0 */
#ifndef _LINUX_LINEAGE_RA_POLICY_H
#define _LINUX_LINEAGE_RA_POLICY_H

/* Pure page-range arithmetic, shared by the kernel and userspace tests.
 * Keep the original async marker only if it is inside the surviving range.
 * Bounds/end are exclusive. Normal callers do not call this helper.
 */
static inline int lineage_ra_clip_window(unsigned long index,
		unsigned long lower, unsigned long upper,
		unsigned long *start, unsigned long *nr,
		unsigned long *lookahead)
{
	unsigned long end, mark, count, maximum = ~0UL;
	int marker_valid;

	count = *nr < maximum - index ? *nr : maximum - index;
	end = index + count;
	if (index >= lower && count == *nr && end <= upper) {
		*start = index;
		return 1;
	}
	marker_valid = *lookahead <= count;
	mark = end - (*lookahead < count ? *lookahead : count);
	*start = index > lower ? index : lower;
	if (end > upper)
		end = upper;
	if (*start >= end)
		return 0;
	*nr = end - *start;
	*lookahead = marker_valid && mark >= *start && mark < end ? end - mark : 0;
	return 1;
}
#endif
