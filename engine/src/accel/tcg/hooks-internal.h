/*
 * TCG address hooks: translator and vCPU-setup interface.
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */

#ifndef ACCEL_TCG_HOOKS_INTERNAL_H
#define ACCEL_TCG_HOOKS_INTERNAL_H

#include "qemu/bitops.h"
#include "exec/target_page.h"
#include "exec/translation-block.h"
#include "exec/translator.h"

extern bool tcg_hooks_enabled;

/*
 * Guest virtual pages holding a hook site, as a bitmap indexed by a hash
 * of the page number.  Adding a site sets its bit; reclaiming the last
 * site (or mark) under a bit clears it, while no vCPU translates.  A false
 * hit costs only PC-relative code on that page.
 */
#define TCG_HOOKS_PAGE_BITS 20
extern unsigned long tcg_hooks_pages[];

static inline unsigned long tcg_hooks_page_bit(vaddr pc)
{
    return ((uint64_t)(pc >> TARGET_PAGE_BITS) * 0x9e3779b97f4a7c15ull)
           >> (64 - TCG_HOOKS_PAGE_BITS);
}

/*
 * The cflags to look up or translate a TB at @pc with: no CF_PCREL on a
 * page that holds a hook site, so that code there is translated for its
 * virtual address and gets its hooks.  Elsewhere CF_PCREL stays on.
 * CF_HOOKS is in every vCPU's cflags from the first commit on, which
 * flushes (or from its creation, if hooks were inserted or
 * tcg_hooks_prepare() called before).
 * tb_lookup() calls this after a jump-cache miss, and the paths that then
 * translate call it again.
 */
static inline uint32_t tcg_hooks_cflags(vaddr pc, uint32_t cflags)
{
    if (unlikely((cflags & (CF_HOOKS | CF_PCREL)) == (CF_HOOKS | CF_PCREL))) {
        unsigned long b = tcg_hooks_page_bit(pc);

        if (qatomic_read(&tcg_hooks_pages[BIT_WORD(b)]) & BIT_MASK(b)) {
            cflags &= ~CF_PCREL;
        }
    }
    return cflags;
}

/* Mark the pages of sites inserted before the page size was decided. */
void tcg_hooks_vcpu_init(CPUState *cpu);

/*
 * Sites are kept per 64-byte chunk of guest virtual addresses, in lists
 * sorted by pc (hooks.c).  The translator looks a chunk up once per block
 * and chunk, not per instruction, and then follows a cursor: tcg_hooks_xl
 * holds the current chunk (c: NULL if it has no site) and its first site
 * after the block's previous instruction there.  It is read and written
 * only by the translating thread, inside the RCU read-side critical
 * section that translation runs in, and refreshed at each block's first
 * instruction.
 */
#define TCG_HOOKS_CHUNK_BITS 6

typedef struct TCGHookChunk TCGHookChunk;
typedef struct TCGHookSite TCGHookSite;
typedef struct TCGHooksXlate {
    vaddr chunk;
    const TCGHookChunk *c;
    const TCGHookSite *next;    /* the cursor */
    vaddr prev;                 /* the block's previous instruction in this chunk, or -1 */
    bool prev_exact;            /* false: prev is only below the previous instruction's end */
} TCGHooksXlate;
extern __thread TCGHooksXlate tcg_hooks_xl;

void tcg_hooks_gen_chunk(DisasContextBase *db);
void tcg_hooks_gen_insn(DisasContextBase *db);

/*
 * Emit the hook calls for @db->pc_next, if it has a site.  After
 * insn_start, while hooks are in use.  A CF_PCREL block has none: it is
 * not on a hooked page (tcg_hooks_cflags()).  Elsewhere (every block on
 * targets without CF_PCREL) the cost is a compare per instruction and a
 * bitmap test per chunk, plus a lookup per chunk on a hooked page.
 */
static inline void tcg_hooks_gen(DisasContextBase *db)
{
    if (tb_cflags(db->tb) & CF_PCREL) {
        return;
    }
    if (db->num_insns == 1 ||
        (db->pc_next >> TCG_HOOKS_CHUNK_BITS) != tcg_hooks_xl.chunk) {
        tcg_hooks_gen_chunk(db);
    }
    if (tcg_hooks_xl.c) {
        tcg_hooks_gen_insn(db);
    }
}

/*
 * Index a newly linked block that touches a hooked page (hooks in use),
 * forget all on a flush.
 */
void tcg_hooks_tb_linked(TranslationBlock *tb);
void tcg_hooks_tb_flush(void);

#endif
