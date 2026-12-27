// SPDX-License-Identifier: GPL-2.0
/* Controller-only uprobe marker; no changes to VMM or Guest execution. */
__attribute__((noinline, noclone)) void lineage_phase(int phase)
{
    __asm__ volatile("" : : "r"(phase) : "memory");
}
