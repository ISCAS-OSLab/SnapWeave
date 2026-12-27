/* SPDX-License-Identifier: GPL-2.0 */
#ifndef LINEAGE_LOOKUP_H
#define LINEAGE_LOOKUP_H

/* Static four-way
 * interval layout, inspired by Spice's array-layout search. No rmap changes.
 * This is a multiway search tree, not a mutable/leaf-linked database B+ tree.
 */
#ifdef __KERNEL__
#include <linux/types.h>
typedef u64 lineage_u64;
typedef u32 lineage_u32;
#else
#include <stdbool.h>
#include <stdint.h>
typedef uint64_t lineage_u64;
typedef uint32_t lineage_u32;
#endif

struct lineage_extent {
	lineage_u64 start;
	lineage_u64 end;
	lineage_u64 source_offset;
	lineage_u32 source_id;
	/* Uses the former trailing padding; meaningful in tree copies only. */
	lineage_u32 sorted_index;
};

#define LINEAGE_TREE_KEYS 3
#define LINEAGE_TREE_FANOUT 4
struct lineage_lookup_node {
	struct lineage_extent keys[LINEAGE_TREE_KEYS];
};
struct lineage_lookup_result {
	const struct lineage_extent *extent;
	/* Rank of the next override, or count when no next override exists. */
	lineage_u32 insertion;
	/* Containing override or default gap. Unbounded tail is clamped to RAM. */
	lineage_u64 run_start;
	lineage_u64 run_end;
};

static inline struct lineage_lookup_result
lineage_lookup_array(const struct lineage_extent *extents, lineage_u32 count,
		     lineage_u64 offset)
{
	lineage_u32 low = 0, high = count;
	while (low < high) {
		lineage_u32 mid = low + (high - low) / 2;
		const struct lineage_extent *e = &extents[mid];
		if (offset < e->start)
			high = mid;
		else if (offset >= e->end)
			low = mid + 1;
		else
			return (struct lineage_lookup_result){e, mid, e->start, e->end};
	}
	return (struct lineage_lookup_result){0, low,
		low ? extents[low - 1].end : 0,
		low < count ? extents[low].start : ~(lineage_u64)0};
}

static inline lineage_u32 lineage_tree_nodes(lineage_u32 count)
{
	return count / LINEAGE_TREE_KEYS + !!(count % LINEAGE_TREE_KEYS);
}

static void lineage_tree_fill(struct lineage_lookup_node *nodes,
		lineage_u32 node_count, const struct lineage_extent *extents,
		lineage_u32 count, lineage_u32 *position, lineage_u64 node)
{
	unsigned int k;
	if (node >= node_count)
		return;
	for (k = 0; k < LINEAGE_TREE_KEYS; k++) {
		lineage_tree_fill(nodes, node_count, extents, count, position,
				  node * LINEAGE_TREE_FANOUT + 1 + k);
		if (*position < count) {
			nodes[node].keys[k] = extents[*position];
			nodes[node].keys[k].sorted_index = (*position)++;
		} else {
			/* Invalid slots compare greater than every real interval. */
			nodes[node].keys[k] = (struct lineage_extent){0};
			nodes[node].keys[k].sorted_index = count;
		}
	}
	lineage_tree_fill(nodes, node_count, extents, count, position,
			  node * LINEAGE_TREE_FANOUT + LINEAGE_TREE_FANOUT);
}

static inline void lineage_tree_build(struct lineage_lookup_node *nodes,
		const struct lineage_extent *extents, lineage_u32 count)
{
	lineage_u32 position = 0;
	lineage_tree_fill(nodes, lineage_tree_nodes(count), extents, count,
			  &position, 0);
}

static inline struct lineage_lookup_result
lineage_lookup_tree(const struct lineage_lookup_node *nodes,
		    lineage_u32 node_count, lineage_u32 count, lineage_u64 offset)
{
	lineage_u64 node = 0;
	lineage_u32 next = count;
	lineage_u64 previous_end = 0, next_start = ~(lineage_u64)0;
	while (node < node_count) {
		unsigned int k;
		for (k = 0; k < LINEAGE_TREE_KEYS; k++) {
			const struct lineage_extent *e = &nodes[node].keys[k];
			if (e->sorted_index == count)
				break;
			if (offset < e->start) {
				next = e->sorted_index;
				next_start = e->start;
				break;
			}
			if (offset < e->end)
				return (struct lineage_lookup_result){e, e->sorted_index,
					e->start, e->end};
			previous_end = e->end;
		}
		node = node * LINEAGE_TREE_FANOUT + 1 + k;
	}
	return (struct lineage_lookup_result){0, next, previous_end, next_start};
}
#endif
