#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "panda/debug.h"
#include "panda/plugin.h"
#include "panda/common.h"
#include "panda/callbacks/cb-support.h"
#include "exec/translator.h"
#include "exec/translation-block.h"
#include "accel/tcg/cpu-loop.h"
#include "accel/tcg/cpu-ops.h"
#include "tcg/tcg.h"
#include "tcg/tcg-op.h"
#include "exec/plugin-gen.h"
#include "panda/panda_qemu_plugin_helpers.h"
#include "callbacks-int.h"
#include "panda/hooks.h"
#include "qemu/plugin.h"
#include "qemu/plugin-memory.h"
#include "exec/memopidx.h"
#include "qemu/rcu.h"
#include "qemu/thread.h"
#include "system/memory.h"
#include "system/replay.h"
#include "translate-int.h"
#include "accel/tcg/tb-context.h"
#include "system/tcg.h"
#include "exec/tb-flush.h"
#include "panda/syscall-pair-tcg.h"


/* qemu_get_cpu walks the vCPU list; the bridge asks on every callback. Cache the pointer by
 * index, filled on first use and dropped when the vCPU goes (the bridge's vCPU exit). */
#define PANDA_CPU_CACHE 256
static CPUState *panda_cpu_cache[PANDA_CPU_CACHE];

CPUState* panda_cpu_by_index(int index){
    if (likely((unsigned) index < PANDA_CPU_CACHE)) {
        CPUState *c = qatomic_read(&panda_cpu_cache[index]);
        if (likely(c)) {
            return c;
        }
    }
    CPUState *cpu = qemu_get_cpu(index);
    if (cpu && (unsigned) index < PANDA_CPU_CACHE) {
        qatomic_set(&panda_cpu_cache[index], cpu);
    }
    return cpu;
}

void panda_cpu_cache_forget(int index){
    if ((unsigned) index < PANDA_CPU_CACHE) {
        qatomic_set(&panda_cpu_cache[index], NULL);
    }
}

CPUState* panda_cpu_in_translate(void){
    return tcg_ctx->cpu;
}

TranslationBlock * panda_get_tb(struct qemu_plugin_tb *tb){
    const DisasContextBase *db = tcg_ctx->plugin_db;
    return db->tb;
}

static bool panda_has_callback_registered(panda_cb_type type){
    return panda_cbs[type] != NULL;
}

static bool panda_any_enabled(panda_cb_type type);

static bool panda_block_cb_is_end(panda_cb_type type){
    return type == PANDA_CB_AFTER_BLOCK_EXEC || type == PANDA_CB_END_BLOCK_EXEC;
}

static const panda_cb_type block_cb_types[] = {
    PANDA_CB_BEFORE_BLOCK_EXEC, PANDA_CB_AFTER_BLOCK_EXEC, PANDA_CB_START_BLOCK_EXEC,
    PANDA_CB_END_BLOCK_EXEC, PANDA_CB_BEFORE_BLOCK_EXEC_INVALIDATE_OPT,
};

/* Block instrumentation has two parts, each on from the first registration of a callback of its
 * kind and on for the rest of the run, however many are later unregistered: entry sites (entry
 * kind) and end sites with the end's address store (end kind). Registering one kind and later the
 * other flushes twice. Enabling, disabling, registering and unregistering after that
 * change only the gates: no flush, no retranslation, and translations made after any later flush
 * (a full code buffer, loadvm) carry it too. With no block callback ever registered, blocks carry
 * nothing. */
static unsigned block_instrumented;     /* PANDA_BRIDGE_BLOCK, PANDA_BRIDGE_END: sticky */

static unsigned panda_block_instrumented(void){
    unsigned have = qatomic_read(&block_instrumented);
    if (have != (PANDA_BRIDGE_BLOCK | PANDA_BRIDGE_END)) {
        unsigned now = have;
        for (size_t i = 0; i < ARRAY_SIZE(block_cb_types); i++) {
            if (panda_has_callback_registered(block_cb_types[i])) {
                now |= panda_block_cb_is_end(block_cb_types[i]) ? PANDA_BRIDGE_END : PANDA_BRIDGE_BLOCK;
            }
        }
        if (now != have) {
            qatomic_or(&block_instrumented, now);
        }
    }
    return qatomic_read(&block_instrumented);
}

unsigned panda_bridge_wants(void){
    unsigned wants = 0;
    if (panda_has_callback_registered(PANDA_CB_INSN_TRANSLATE)) {
        wants |= PANDA_BRIDGE_INSN;
    }
    wants |= panda_block_instrumented();
    return wants;
}

/* The bridge's translation callback (vcpu_tb_trans) is registered with QEMU only once something
 * needs translation-time work: a block callback, insn_translate, a memory callback, block_translate
 * or coverage. Until then QEMU translates as it does without plugins: no plugin_gen pass, no
 * plugin ops, and no store of each access's value for memory callbacks. */
static qemu_plugin_id_t tb_trans_id;
static qemu_plugin_vcpu_tb_trans_cb_t tb_trans_cb;
static bool tb_trans_registered;

static bool panda_bridge_needs_tb_trans(void){
    /* Not for block callbacks alone: QEMU's translator emits those (panda_block_gen). */
    return (panda_bridge_wants() & PANDA_BRIDGE_INSN) || panda_memcb_rw(false) || panda_memcb_rw(true)
           || panda_has_callback_registered(PANDA_CB_BLOCK_TRANSLATE) || panda_cov.on
           || panda_cov_blocks_active();
}

/* Register the bridge's translation callback the first time something needs it; never
 * unregistered. QEMU copies its event mask to each vCPU as queued work (and flushes that vCPU's jump
 * cache): callers that need already-translated blocks instrumented request their flush after this,
 * so every vCPU runs the mask update before it runs code from after the flush. Called with
 * panda_cbs_lock held (panda_cb_list_changed), and registering takes QEMU's plugin.lock: QEMU calls
 * no PANDA code with plugin.lock held. */
void panda_bridge_tb_trans_sync(void){
    if (qatomic_read(&tb_trans_registered) || !tb_trans_cb || !panda_bridge_needs_tb_trans()) {
        return;
    }
    /* Register first, then publish the flag: a caller that sees the flag (panda_cov_enable runs
     * without panda_cbs_lock) may flush and translate at once, and must find tb_trans in place.
     * Two callers can both get here; registering twice is idempotent (do_plugin_register_cb). */
    qemu_plugin_register_vcpu_tb_trans_cb(tb_trans_id, tb_trans_cb, NULL);
    qatomic_set(&tb_trans_registered, true);
}

void panda_bridge_set_tb_trans(qemu_plugin_id_t id, qemu_plugin_vcpu_tb_trans_cb_t cb){
    tb_trans_id = id;
    tb_trans_cb = cb;
    panda_bridge_tb_trans_sync();       /* callbacks registered before the bridge was installed */
}

/* Whether a vCPU's translations go through QEMU's plugin translation path: the bit
 * plugin_gen_tb_start tests (set by queued work on that vCPU after the registration). */
bool panda_bridge_tb_trans_on(int cpu_index){
    CPUState *cpu = qemu_get_cpu(cpu_index);
    return cpu && cpu->plugin_state
           && test_bit(QEMU_PLUGIN_EV_VCPU_TB_TRANS, cpu->plugin_state->event_mask);
}

/* The pages of translated blocks that carry instrumentation of a kind that can be turned off
 * (PANDA_INSTR_*): instruction or memory callbacks, block coverage. Once the last callback of a
 * kind is unregistered, or block coverage is off, those blocks still make their calls; the calls
 * find nothing to do, but each costs a call per instruction, access or block for as long as the
 * block stays translated. panda_bridge_drop_instrumented invalidates only these pages: the other
 * translations stay, and the next translation of a dropped block carries only what is still
 * wanted. Pages are ram addresses, so invalidating a recorded page is safe whatever happened to
 * its blocks since; a full flush empties the record (tb_flush_count). Edge coverage is not
 * recorded: its calls test a gate inline (panda_plugin_interface.c), so its leftovers cost no
 * call. */
static QemuMutex instr_lock;
static GHashTable *instr_pages;         /* page -> PANDA_INSTR_* kinds */
static unsigned instr_flush_count;
/* Blocks noted with each kind (bit i of PANDA_INSTR_*) since the last full flush or drop of it */
static size_t instr_tbs[4];
static unsigned instr_pending;          /* kinds whose drop is queued and has not run yet */

static void __attribute__((constructor)) instr_lock_init(void){
    qemu_mutex_init(&instr_lock);
}

/* With instr_lock held: forget the pages recorded before the last full flush. */
static void instr_flushed(void){
    unsigned n = qatomic_read(&tb_ctx.tb_flush_count);
    if (n != instr_flush_count) {
        instr_flush_count = n;
        g_hash_table_remove_all(instr_pages);
        memset(instr_tbs, 0, sizeof(instr_tbs));
    }
}

static void instr_note_page(tb_page_addr_t addr, unsigned kinds){
    if (addr == (tb_page_addr_t) -1) {
        return;
    }
    gpointer page = (gpointer) (uintptr_t) (addr & TARGET_PAGE_MASK);
    unsigned have = GPOINTER_TO_UINT(g_hash_table_lookup(instr_pages, page));
    if ((have | kinds) != have) {
        g_hash_table_insert(instr_pages, page, GUINT_TO_POINTER(have | kinds));
    }
}

void panda_bridge_note_instrumented(struct qemu_plugin_tb *ptb, unsigned kinds){
    TranslationBlock *tb = panda_get_tb(ptb);

    QEMU_LOCK_GUARD(&instr_lock);
    if (!instr_pages) {
        instr_pages = g_hash_table_new(g_direct_hash, g_direct_equal);
    }
    instr_flushed();
    for (int i = 0; i < ARRAY_SIZE(instr_tbs); i++) {
        if (kinds & (1u << i)) {
            instr_tbs[i]++;
        }
    }
    instr_note_page(tb_page_addr0(tb), kinds);
    instr_note_page(tb_page_addr1(tb), kinds);
}

/* With instr_lock held: whether a full flush costs less than dropping the blocks of @kinds.
 * Dropping walks every block on the recorded pages (about 2 us each, all of it exclusive work);
 * a flush costs a few ms whatever the cache holds. Afterwards both retranslate the code that
 * still runs: after a drop only its instrumented part, after a flush all of it. So the drop wins
 * when the instrumented blocks are a small part of the cache (code instrumented for one program,
 * say), and the flush wins when they are most of it (instrumentation on since boot): then both
 * retranslate the same working set and the flush skips the walk. The measure is the blocks noted
 * with these kinds against the blocks translated since the last flush (tcg_nb_tbs: both count
 * blocks since invalidated, alike), and the cut is half. */
static bool instr_flush_cheaper(unsigned kinds){
    size_t noted = 0;
    for (int i = 0; i < ARRAY_SIZE(instr_tbs); i++) {
        if (kinds & (1u << i)) {
            noted = MAX(noted, instr_tbs[i]);
        }
    }
    return noted && noted * 2 > tcg_nb_tbs();
}

/* Exclusive work: no vCPU runs or translates a block meanwhile. One work serves every drop
 * requested before it starts (instr_pending). A full flush that is queued and has not run yet
 * drops everything anyway; one that ran since the request emptied the record. */
static void instr_drop_work(CPUState *cpu, run_on_cpu_data unused){
    g_autoptr(GArray) pages = g_array_new(false, false, sizeof(tb_page_addr_t));
    GHashTableIter it;
    gpointer page, have;
    bool flush = false;

    qemu_mutex_lock(&instr_lock);
    unsigned kinds = qatomic_xchg(&instr_pending, 0);
    if (instr_pages && kinds && !qatomic_read(&panda_please_flush_tb)) {
        instr_flushed();
        flush = instr_flush_cheaper(kinds);
        g_hash_table_iter_init(&it, instr_pages);
        while (!flush && g_hash_table_iter_next(&it, &page, &have)) {
            unsigned left = GPOINTER_TO_UINT(have) & ~kinds;
            if (left == GPOINTER_TO_UINT(have)) {
                continue;
            }
            tb_page_addr_t addr = (uintptr_t) page;
            g_array_append_val(pages, addr);
            if (left) {
                g_hash_table_iter_replace(&it, GUINT_TO_POINTER(left));
            } else {
                g_hash_table_iter_remove(&it);
            }
        }
        for (int i = 0; i < ARRAY_SIZE(instr_tbs); i++) {
            if (kinds & (1u << i)) {
                instr_tbs[i] = 0;
            }
        }
    }
    qemu_mutex_unlock(&instr_lock);
    if (flush) {
        panda_syscall_pair_flushing(cpu);   /* as panda_flush_tb_work */
        tb_flush__exclusive_or_serial();    /* empties the record (tb_flush_count) */
        return;
    }
    for (guint i = 0; i < pages->len; i++) {
        tb_page_addr_t addr = g_array_index(pages, tb_page_addr_t, i);
        tb_invalidate_phys_range(NULL, addr, addr | ~(tb_page_addr_t) TARGET_PAGE_MASK);
    }
}

/* A leftover call costs time, not correctness (it finds its callbacks or coverage off), so the
 * work is queued on one vCPU (the caller's, from a vCPU), and the caller doesn't wait for it.
 * Nothing is queued while a full flush is requested and has not run (panda_do_flush_tb), or
 * while a drop is queued already: that work drops these kinds too. */
void panda_bridge_drop_instrumented(unsigned kinds){
    CPUState *cpu = current_cpu;

    if (!first_cpu || !tcg_enabled() || !kinds || qatomic_read(&panda_please_flush_tb)) {
        return;
    }
    if (qatomic_fetch_or(&instr_pending, kinds)) {
        return;
    }
    if (!cpu || !qemu_cpu_is_self(cpu)) {
        cpu = first_cpu;
    }
    async_safe_run_on_cpu(cpu, instr_drop_work, RUN_ON_CPU_NULL);
    cpu_exit(cpu);
}

/* Per-vCPU engine state is kept in arrays of this many slots, by cpu_index. */
#define PANDA_BLOCK_SLOTS 1024

/* The block gates: one byte per vCPU (CPUState.plugin_tb_gates) that the instrumentation loads at a
 * fixed offset from env and tests before it calls out. The instrumentation is there while a block
 * callback is registered; the gate says whether a call can do anything on this vCPU now:
 *
 * - PANDA_BLOCK_GATE_ENTRY / _END: an enabled callback of the kind is unfiltered, or one of the
 *   enabled callbacks' process filters (gate_mask) meets the vCPU's current mask. A filtered
 *   callback outside its process then costs the inline test, not a call-out the dispatcher skips.
 * - PANDA_BLOCK_GATE_SPLIT: any block callback is enabled, whatever its filter. The replay's split
 *   path (panda_block_gate_for) tests only this bit, so whether a split is hidden never depends on
 *   the process, and record and replay see the same blocks; its dispatchers apply the filters.
 *
 * Two kinds of writers. A callback change (register, enable, disable, filter) recomputes the
 * globals and every vCPU's byte, from any thread, under panda_cbs_lock (panda_block_gates_update).
 * A vCPU whose process mask changes recomputes its own byte, on its own thread
 * (panda_block_gates_cpu). Each vCPU's byte is computed and stored under its gate_lock, from the
 * mask and globals read inside it: the mask is stored before the vCPU takes the lock and the
 * globals before the update takes it, so whichever critical section is second reads both new
 * values and its store is the last. Translated code reads the byte with a plain load: a block that
 * reads it while it changes makes one call more (the dispatchers check enable state and filters)
 * or one fewer, as when an enable races the block. A vCPU created after an update gets its gates
 * from the bridge's vCPU init (panda_block_gates_sync); until then its byte is zero. */
static uint8_t gate_all;            /* gate bits open on every vCPU */
static uint64_t gate_mask[2];       /* [0] entry, [1] end: union of enabled filtered callbacks */
static QemuSpin gate_lock[PANDA_BLOCK_SLOTS];   /* zero: unlocked */

static void gate_scan(panda_cb_type type, uint8_t bit, uint8_t *all, uint64_t *mask){
    for (panda_cb_list *plist = panda_cbs[type]; plist != NULL; plist = plist->next) {
        if (qatomic_read(&plist->enabled)) {
            uint64_t m = qatomic_read(&((PandaCallbackEntry *)plist)->proc_mask);
            *all |= PANDA_BLOCK_GATE_SPLIT;
            if (m) {
                *mask |= m;
            } else {
                *all |= bit;
            }
        }
    }
}

static void gate_write(CPUState *cpu){
    QemuSpin *lock = &gate_lock[(unsigned) cpu->cpu_index % PANDA_BLOCK_SLOTS];
    qemu_spin_lock(lock);
    uint64_t pm = panda_proc_filter_mask(cpu);
    uint8_t g = qatomic_read(&gate_all);
    if (qatomic_read(&gate_mask[0]) & pm) {
        g |= PANDA_BLOCK_GATE_ENTRY;
    }
    if (qatomic_read(&gate_mask[1]) & pm) {
        g |= PANDA_BLOCK_GATE_END;
    }
    qatomic_set(&cpu->plugin_tb_gates, g);
    qemu_spin_unlock(lock);
}

void panda_block_gates_cpu(CPUState *cpu){
    gate_write(cpu);
}

void panda_block_gates_update(void){
    uint8_t all = 0;
    uint64_t mask[2] = { 0, 0 };
    CPUState *cpu;

    gate_scan(PANDA_CB_START_BLOCK_EXEC, PANDA_BLOCK_GATE_ENTRY, &all, &mask[0]);
    gate_scan(PANDA_CB_BEFORE_BLOCK_EXEC, PANDA_BLOCK_GATE_ENTRY, &all, &mask[0]);
    gate_scan(PANDA_CB_BEFORE_BLOCK_EXEC_INVALIDATE_OPT, PANDA_BLOCK_GATE_ENTRY, &all, &mask[0]);
    gate_scan(PANDA_CB_END_BLOCK_EXEC, PANDA_BLOCK_GATE_END, &all, &mask[1]);
    gate_scan(PANDA_CB_AFTER_BLOCK_EXEC, PANDA_BLOCK_GATE_END, &all, &mask[1]);
    qatomic_set(&gate_all, all);
    qatomic_set(&gate_mask[0], mask[0]);
    qatomic_set(&gate_mask[1], mask[1]);
    WITH_RCU_READ_LOCK_GUARD() {
        CPU_FOREACH(cpu) {
            gate_write(cpu);
        }
    }
}

uint64_t panda_bridge_virt_to_phys(CPUState *cpu, uint64_t vaddr){
    hwaddr pa = panda_virt_to_phys(cpu, vaddr);
    return pa == (hwaddr) -1 ? (uint64_t) -1 : (uint64_t) pa;
}

/* On a TLB miss before the access: the page walk (panda_translate_page, as panda_virt_to_phys)
 * and, if @is_io, whether the access will go to a device. That is what tlb_set_page_full decides
 * (TLB_MMIO) when the access fills the TLB: a load goes to a device unless the page is RAM or ROMD
 * (a ROM device's reads come from its RAM), a store unless the page is RAM (a ROMD write goes to
 * the device). The walk's transaction attributes pick the address space, as the fill does. */
static uint64_t before_phys_walk(CPUState *cpu, uint64_t vaddr, bool is_store, bool *is_io){
    TranslateForDebugResult res;
    uint64_t page = vaddr & TARGET_PAGE_MASK;
    if (!panda_translate_page(cpu, page, &res, true)) {
        return (uint64_t) -1;
    }
    hwaddr pa = (res.physaddr & TARGET_PAGE_MASK) | (vaddr & ~TARGET_PAGE_MASK);
    if (is_io) {
        AddressSpace *as = cpu_get_address_space(cpu, cpu_asidx_from_attrs(cpu, res.attrs));
        hwaddr xlat, len = 1;
        MemoryRegion *mr;

        RCU_READ_LOCK_GUARD();
        mr = address_space_translate(as, pa, &xlat, &len, is_store, res.attrs);
        *is_io = !memory_region_is_ram(mr) && (is_store || !memory_region_is_romd(mr));
    }
    return pa;
}

/* As qemu_plugin_get_hwaddr, without its complaint on a TLB miss: before the access, the entry it
 * is about to use may not be there yet (first touch since a flush). Only then walk the page tables.
 * A hit is also the faithful answer: it is the translation the access itself will use (a walk
 * would see page-table changes the guest hasn't flushed from its TLB yet). Checked against the
 * walk on every access over cold boots of ubuntu-24.04 x86_64 and aarch64 and debian-13 x86_64
 * plus tests/mem.py: ~3.2e9 hits, no mismatch. A hit's is_io is the entry's TLB_MMIO for this
 * direction; a miss looks the region up (before_phys_walk), only when @is_io is asked for. */
uint64_t panda_bridge_before_phys(CPUState *cpu, uint32_t info, uint64_t vaddr, bool is_store,
                                  bool *is_io){
    struct qemu_plugin_hwaddr h;

    if (is_io) {
        *is_io = false;
    }
    if (tlb_plugin_lookup(cpu, vaddr, get_mmuidx(info), is_store, &h)) {
        if (is_io) {
            *is_io = h.is_io;
        }
        return h.phys_addr;
    }
    return before_phys_walk(cpu, vaddr, is_store, is_io);
}

int panda_memcb_rw(bool is_store){
    int rw = 0;
    if (is_store ? panda_has_callback_registered(PANDA_CB_VIRT_MEM_BEFORE_WRITE)
                   || panda_has_callback_registered(PANDA_CB_PHYS_MEM_BEFORE_WRITE)
                   || panda_has_callback_registered(PANDA_CB_MMIO_BEFORE_WRITE)
                 : panda_has_callback_registered(PANDA_CB_VIRT_MEM_BEFORE_READ)
                   || panda_has_callback_registered(PANDA_CB_PHYS_MEM_BEFORE_READ)) {
        rw |= QEMU_PLUGIN_MEM_BEFORE;
    }
    if (is_store ? panda_has_callback_registered(PANDA_CB_VIRT_MEM_AFTER_WRITE)
                   || panda_has_callback_registered(PANDA_CB_PHYS_MEM_AFTER_WRITE)
                 : panda_has_callback_registered(PANDA_CB_VIRT_MEM_AFTER_READ)
                   || panda_has_callback_registered(PANDA_CB_PHYS_MEM_AFTER_READ)
                   || panda_has_callback_registered(PANDA_CB_MMIO_AFTER_READ)) {
        rw |= QEMU_PLUGIN_MEM_AFTER;
    }
    return rw ? rw | (is_store ? QEMU_PLUGIN_MEM_W : QEMU_PLUGIN_MEM_R) : 0;
}

static bool panda_any_enabled(panda_cb_type type);

/* Enabled, not merely registered: a registered-but-disabled callback keeps its instrumentation, so
 * enabling it needs no retranslation, but costs nothing beyond this test while disabled. That
 * matters most before an access, where the physical address takes a TLB lookup and a page walk on
 * a miss: for a disabled phys_mem_before_* callback (api.py, mem.py: registered disabled, enabled
 * in a window) that walk on every access made a HZ=1000 guest (ubuntu-24.04) so slow its serial
 * console stopped answering. After an access the address is a TLB lookup, done only for an
 * enabled phys_mem_after_* or mmio_after_read callback; with virt_mem_* callbacks alone the
 * bridge passes no physical address. */
/* panda_memcb_needs per [is_store][is_before], kept by panda_memcb_needs_update: the bridge asks on
 * every memory event, and walking the lists there cost more than the lookups it saves. */
static uint8_t panda_memcb_needs_tab[2][2];

void panda_memcb_needs_update(void){
    static const panda_cb_type virt[2][2] = {
        { PANDA_CB_VIRT_MEM_AFTER_READ, PANDA_CB_VIRT_MEM_BEFORE_READ },
        { PANDA_CB_VIRT_MEM_AFTER_WRITE, PANDA_CB_VIRT_MEM_BEFORE_WRITE },
    };
    static const panda_cb_type phys[2][2] = {
        { PANDA_CB_PHYS_MEM_AFTER_READ, PANDA_CB_PHYS_MEM_BEFORE_READ },
        { PANDA_CB_PHYS_MEM_AFTER_WRITE, PANDA_CB_PHYS_MEM_BEFORE_WRITE },
    };
    for (int is_store = 0; is_store < 2; is_store++) {
        for (int is_before = 0; is_before < 2; is_before++) {
            unsigned needs = 0;
            if (panda_any_enabled(phys[is_store][is_before])) {
                needs |= PANDA_MEMCB_DISPATCH | PANDA_MEMCB_PHYS;
            } else if (panda_any_enabled(virt[is_store][is_before])) {
                needs |= PANDA_MEMCB_DISPATCH;
            }
            if (is_store == is_before
                && panda_any_enabled(is_store ? PANDA_CB_MMIO_BEFORE_WRITE : PANDA_CB_MMIO_AFTER_READ)) {
                needs |= PANDA_MEMCB_MMIO;
            }
            qatomic_set(&panda_memcb_needs_tab[is_store][is_before], needs);
        }
    }
}

unsigned panda_memcb_needs(bool is_store, bool is_before){
    return qatomic_read(&panda_memcb_needs_tab[is_store][is_before]);
}

/* io_prepare's test: a device access from an instruction that is not the last of its TB makes it
 * rewind the TB (cpu_io_recompile) and run the instruction again in a TB of its own. */
bool panda_bridge_io_rewinds(CPUState *cpu){
    return !cpu->neg.can_do_io;
}

/* Only invalidate_opt retains state, to avoid invalidating its fresh translation.
 * No block-entry/end pairing, deferred callbacks or per-block stores. */
static struct {
    bool skip;
    uint64_t pc;
} invalidated[PANDA_BLOCK_SLOTS];

/* Per vCPU, the block whose end callbacks are running (panda_block_end), for panda_tb_pc. One
 * cache line each: MTTCG vCPUs write theirs at every block end (neighbouring words made those
 * writes contend), and a thread-local costs a __tls_get_addr call per access in this library. */
static struct {
    TranslationBlock *tb;
    /* panda_block_replay_split: the block ending now continues in the replay's next TB. */
    bool split;
} QEMU_ALIGNED(64) ending[PANDA_BLOCK_SLOTS];

/* A block shared between virtual addresses (CF_PCREL, not bound to one) has no address of its own:
 * it is the one it runs at. That is the PC at its start (and in after_block_translate); at its end
 * the PC has moved on, and the address is the one the block stored at its start
 * (CPUState.plugin_tb_vaddr, which a block with end instrumentation stores). */
target_ulong panda_tb_pc(CPUState *cpu, TranslationBlock *tb)
{
    if (!tb) {
        return 0;
    }
    if (tb_pc_exact(tb)) {
        return tb->pc;
    }
    cpu = cpu ? cpu : current_cpu;
    if (!cpu) {
        return 0;
    }
    if ((unsigned) cpu->cpu_index < PANDA_BLOCK_SLOTS && ending[cpu->cpu_index].tb == tb) {
        return cpu->plugin_tb_vaddr;
    }
    return cpu->cc->get_pc(cpu);
}

/* A block whose end callbacks left by a longjmp (qemu_plugin_set_pc) stays marked. Harmless while
 * it is that block: entered again, it stores its address before any callback asks. Forget it
 * before a translation, after which its TB may have been freed and the pointer reused. */
void panda_block_translate_begin(CPUState *cpu){
    unsigned index = cpu->cpu_index;
    if (index < PANDA_BLOCK_SLOTS && ending[index].tb) {
        ending[index].tb = NULL;
    }
}

static bool panda_any_enabled(panda_cb_type type){
    for (panda_cb_list *plist = panda_cbs[type]; plist != NULL; plist = plist->next) {
        if (qatomic_read(&plist->enabled)) {
            return true;
        }
    }
    return false;
}

/*
 * Logical blocks in a replay. When the recording took an exception in the middle of a block (a
 * page fault at its k-th instruction, say), the block started (before_block_exec) and was left
 * without completing (no after_block_exec). The replay cannot run that block as it was: it runs
 * to the exception's instruction count, so cpu_loop_exec_tb truncates the TB to the k-1
 * instructions the budget has left (cflags | count), and that TB completes normally; then
 * cpu_handle_exception runs a one-instruction TB at the faulting pc, without icount and with
 * CF_NOIRQ, to raise the exception the log holds. Without care the replay reports one more block,
 * started and completed, for each such exception. Hide the split: the truncated TB doesn't
 * complete (no end callbacks) and the exception TB doesn't start (no start callbacks), so the
 * replay reports the recording's block, started at its pc and left by the exception.
 *
 * A device access does the same from the other side. In the recording, an access from an
 * instruction that isn't its TB's last is rewound (cpu_io_recompile): the block started, is left
 * without completing, and the instructions up to the access run again in a TB that has no block
 * callbacks (CF_MEMI_ONLY). When the log has an event right after that access, the replay's TB is
 * cut there, the access is its last instruction and nothing is rewound: hide that TB's end too.
 * io_prepare stores the access's host pc in cpu->mem_io_pc, which the cut TB's start clears.
 * (A recording whose own TB was cut at a timer deadline right after a device access completed
 * that block; its replay can't tell it from the rewound case. That needs a deadline to fall on
 * the very instruction after a device access.)
 *
 * At the truncated TB's end the replay's next step is fixed: its budget is spent, and
 * cpu_handle_exception runs the exception TB iff the log's next event is an exception, which is
 * what replay_has_exception tells us here. The vCPU thread holds the replay mutex while it runs
 * TBs (icount_prepare_for_run), and the icount read is allowed: a TB's last instruction (and its
 * end, after it) can do I/O.
 *
 * Only TBs with an instruction count in their cflags take this path, i.e. TBs cut to an icount
 * budget: a load and a test per block end, nothing more, and nothing outside record/replay.
 */
#define PANDA_CUT_HIDE_END   1   /* the recording didn't complete this block */
#define PANDA_CUT_HIDE_START 2   /* and the next TB, the exception TB, is the rest of it */
static int __attribute__((noinline)) panda_block_replay_split(CPUState *cpu, TranslationBlock *tb){
    int hide = 0;
    if (replay_mode == REPLAY_MODE_PLAY && (tb_cflags(tb) & CF_USE_ICOUNT)
        && cpu->neg.icount_decr.u16.low + cpu->icount_extra == 0) {
        if (cpu->mem_io_pc) {
            hide |= PANDA_CUT_HIDE_END;
        }
        if (replay_mutex_locked() && replay_has_exception()) {
            hide |= PANDA_CUT_HIDE_END | PANDA_CUT_HIDE_START;
        }
    }
    return hide;
}

/* The one-instruction TB cpu_handle_exception runs to raise a logged exception. */
static inline bool panda_block_is_replay_exception(TranslationBlock *tb){
    uint32_t cflags = tb_cflags(tb);
    return (cflags & (CF_COUNT_MASK | CF_USE_ICOUNT | CF_NOIRQ)) == (CF_NOIRQ | 1);
}

/* The split's two halves are called while any block callback is enabled (PANDA_BLOCK_GATE_SPLIT),
 * whatever its kind and process filter: the decision is taken at the cut TB's end (from what its
 * entry cleared) and consumed at the exception TB's entry, so both must run whenever either could,
 * and a gate that followed the process (which can change inside the cut TB) could run one without
 * the other. A TB cut to the budget ends once per budget expiry, and an exception TB runs once per
 * logged exception: the extra calls are that rare, and their dispatchers skip the disabled and
 * filtered-out callbacks. */
unsigned panda_block_gate_for(TranslationBlock *tb, bool end){
    uint32_t cflags = tb_cflags(tb);
    if (((cflags & CF_COUNT_MASK) && (cflags & CF_USE_ICOUNT))
        || (!end && panda_block_is_replay_exception(tb))) {
        return PANDA_BLOCK_GATE_SPLIT;
    }
    return end ? PANDA_BLOCK_GATE_END : PANDA_BLOCK_GATE_ENTRY;
}

/* At the outgoing edge, after guest operations and PC updates. @count: the TB may have an
 * instruction count in its cflags (decided at translation for the direct calls below). */
static inline __attribute__((always_inline))
void block_end(CPUState *cpu, TranslationBlock *tb, const bool count)
{
    unsigned index = cpu->cpu_index;

    if (count && unlikely(tb_cflags(tb) & CF_COUNT_MASK) && index < PANDA_BLOCK_SLOTS) {
        int hide = panda_block_replay_split(cpu, tb);
        if (hide) {
            /* Not completed in the recording (see panda_block_replay_split). */
            ending[index].split = hide & PANDA_CUT_HIDE_START;
            return;
        }
    }
    if (index < PANDA_BLOCK_SLOTS) {
        ending[index].tb = tb;
    }
    /* The end gate opens for either list: call each only when it has a callback. */
    if (unlikely(panda_cbs[PANDA_CB_END_BLOCK_EXEC])) {
        panda_callbacks_end_block_exec(cpu, tb);
    }
    /* Compatibility spelling: normal completion only, like end_block_exec. */
    if (unlikely(panda_cbs[PANDA_CB_AFTER_BLOCK_EXEC])) {
        panda_callbacks_after_block_exec_dispatch(cpu, tb, TB_EXIT_IDX0);
    }
    if (index < PANDA_BLOCK_SLOTS) {
        ending[index].tb = NULL;
    }
}

void panda_block_end(CPUState *cpu, TranslationBlock *tb)
{
    block_end(cpu, tb, true);
}

G_NORETURN void panda_block_leave_at_start(CPUState *cpu, TranslationBlock *tb);

/* before_block_exec_invalidate_opt: a callback asked for this block to be translated again before
 * it runs. Drop its TB (the part on its first page is enough to make the lookup miss) and leave
 * it; the next start at this pc is the new TB's and isn't asked again, as in PANDA's
 * after_find_fast. */
static void panda_block_invalidate(CPUState *cpu, TranslationBlock *tb){
    tb_page_addr_t start = tb_page_addr0(tb);
    tb_page_addr_t page_last = start | ~(tb_page_addr_t) TARGET_PAGE_MASK;
    tb_page_addr_t last = start + tb->size - 1;

    if (cpu->cpu_index < PANDA_BLOCK_SLOTS) {
        invalidated[cpu->cpu_index].skip = true;
        invalidated[cpu->cpu_index].pc = panda_current_pc(cpu);
    }
    if (start != (tb_page_addr_t) -1) {
        tb_invalidate_phys_range(cpu, start, MIN(last, page_last));
    }
    panda_block_leave_at_start(cpu, tb);
}

/* Leave a block from its start callback, before its first instruction. Under icount, the TB's
 * prologue (gen_tb_start, before the plugin's TB-start callback) has already taken its whole
 * instruction count from the budget, and cpu_loop_exit_noexc doesn't give it back
 * (cpu_restore_state would): give it back here, or each such exit counts tb->icount instructions
 * that never ran, and a replay drifts from its recording. The PC is the block's (CF_PCREL, or
 * panda_block_sync_pc), unless a callback set another one to go there. */
void panda_block_leave_at_start(CPUState *cpu, TranslationBlock *tb){
    if (tb_cflags(tb) & CF_USE_ICOUNT) {
        cpu->neg.icount_decr.u16.low += tb->icount;
    }
    cpu_loop_exit_noexc(cpu);
}

/* Without CF_PCREL (mips, ppc, any page with a TCG hook), goto_tb chaining leaves the PC store to
 * the unchained exit: at a chained block's start the CPU's PC is still that of some earlier block.
 * Make it this block's, as cpu_tb_exec does for a TB that exits at its entry, before anything reads
 * it (the callbacks, panda_current_pc, cpu_loop_exit_noexc's next lookup). Such code never reads
 * the PC from the CPU state, so this changes nothing for the block itself. CF_PCREL code keeps the
 * PC current. Only here, i.e. only while a block-entry callback is enabled (the gate). */
static inline void panda_block_sync_pc(CPUState *cpu, TranslationBlock *tb){
    if (!(tb_cflags(tb) & CF_PCREL)) {
        const TCGCPUOps *ops = cpu->cc->tcg_ops;
        if (ops->synchronize_from_tb) {
            ops->synchronize_from_tb(cpu, tb);
        } else {
            cpu->cc->set_pc(cpu, tb->pc);
        }
    }
}

/* @sync: the TB may lack CF_PCREL; @count: it may have an instruction count in its cflags. Both
 * are known at translation (panda_block_gen); panda_block_start assumes either. */
static inline __attribute__((always_inline))
void block_start(CPUState *cpu, TranslationBlock *tb, const bool sync, const bool count)
{
    unsigned index = cpu->cpu_index;

    if (sync) {
        panda_block_sync_pc(cpu, tb);
    }
    if (unlikely(index < PANDA_BLOCK_SLOTS && ending[index].split)) {
        ending[index].split = false;
        if (count && panda_block_is_replay_exception(tb)) {
            /* The rest of a block that already started (see panda_block_replay_split). */
            return;
        }
    }
    if (count && unlikely(tb_cflags(tb) & CF_COUNT_MASK)) {
        cpu->mem_io_pc = 0;     /* for panda_block_replay_split at this TB's end */
    }
    if (unlikely(panda_cbs[PANDA_CB_BEFORE_BLOCK_EXEC_INVALIDATE_OPT])) {
        if (index < PANDA_BLOCK_SLOTS && invalidated[index].skip
            && invalidated[index].pc == panda_current_pc(cpu)) {
            invalidated[index].skip = false;
        } else {
            if (index < PANDA_BLOCK_SLOTS) {
                invalidated[index].skip = false;
            }
            if (panda_callbacks_before_block_exec_invalidate_opt(cpu, tb)) {
                panda_block_invalidate(cpu, tb);
            }
        }
    }
    if (unlikely(panda_cbs[PANDA_CB_BEFORE_BLOCK_EXEC])) {
        panda_callbacks_before_block_exec_dispatch(cpu, tb);
    }
    /* start_block_exec also consumes a break request (panda_do_break_exec), which any callback,
     * not only a start_block_exec one, can make: call it when either is there. */
    if (unlikely(panda_cbs[PANDA_CB_START_BLOCK_EXEC]) || unlikely(panda_please_break_exec)) {
        panda_callbacks_start_block_exec(cpu, tb);
    }
}

void panda_block_start(CPUState *cpu, TranslationBlock *tb)
{
    block_start(cpu, tb, true, true);
}

/*
 * Direct calls. The block's instrumentation calls these as TCG helpers, with the vCPU's env and
 * the TB as arguments: no plugin call-out (cpu_index, then a lookup of its CPUState), and what
 * the TB's cflags decide (the PC sync, the replay split's checks) is decided once, at
 * translation, by picking the helper. The gate test before the call is the one the plugin API's
 * gated callbacks make (gen_udata_gated_cb), and so is the cb_flags store around it, so that a
 * callback may use the plugin API's register access as before. Helper flags 0: TCG writes the
 * globals back before the call and reloads them after it (QEMU_PLUGIN_CB_RW_REGS).
 */
#define BLOCK_CPU(env) ((CPUState *)((char *)(env) - sizeof(CPUState)))

static void block_start_any(void *env, TranslationBlock *tb){
    block_start(BLOCK_CPU(env), tb, true, true);
}
static void block_start_pcrel(void *env, TranslationBlock *tb){
    block_start(BLOCK_CPU(env), tb, false, false);
}
static void block_start_nocount(void *env, TranslationBlock *tb){
    block_start(BLOCK_CPU(env), tb, true, false);
}
static void block_end_any(void *env, TranslationBlock *tb){
    block_end(BLOCK_CPU(env), tb, true);
}
static void block_end_nocount(void *env, TranslationBlock *tb){
    block_end(BLOCK_CPU(env), tb, false);
}

#define BLOCK_HELPER(fn) { .func = fn, .name = #fn, .flags = 0, \
    .typemask = dh_typemask(void, 0) | dh_typemask(ptr, 1) | dh_typemask(ptr, 2) }
static TCGHelperInfo block_helpers[] = {
    BLOCK_HELPER(block_start_any), BLOCK_HELPER(block_start_pcrel),
    BLOCK_HELPER(block_start_nocount), BLOCK_HELPER(block_end_any),
    BLOCK_HELPER(block_end_nocount),
};

/* At translation, from QEMU's translator (PluginBlockGen, without the plugin translation path):
 * at the block's entry (@end false) and at each outgoing edge. */
static void panda_block_gen(const TranslationBlock *ctb, bool end)
{
    TranslationBlock *tb = (TranslationBlock *)ctb;
    uint32_t cflags = tb_cflags(tb);
    unsigned gate = panda_block_gate_for(tb, end);
    TCGHelperInfo *info;

    if (cflags & CF_COUNT_MASK) {
        info = &block_helpers[end ? 3 : 0];
    } else if (end) {
        info = &block_helpers[4];
    } else {
        info = &block_helpers[(cflags & CF_PCREL) ? 1 : 2];
    }

    TCGv_i32 gates = tcg_temp_new_i32();
    TCGLabel *skip = gen_new_label();
    tcg_gen_ld8u_i32(gates, tcg_env, offsetof(CPUState, plugin_tb_gates) - sizeof(CPUState));
    tcg_gen_brcondi_i32(TCG_COND_TSTEQ, gates, gate, skip);
    tcg_gen_st_i32(tcg_constant_i32(QEMU_PLUGIN_CB_RW_REGS), tcg_env,
                   offsetof(CPUState, neg.plugin_cb_flags) - sizeof(CPUState));
    tcg_gen_call2(info->func, info, NULL, tcgv_ptr_temp(tcg_env),
                  tcgv_ptr_temp(tcg_constant_ptr(tb)));
    tcg_gen_st_i32(tcg_constant_i32(QEMU_PLUGIN_CB_NO_REGS), tcg_env,
                   offsetof(CPUState, neg.plugin_cb_flags) - sizeof(CPUState));
    gen_set_label(skip);
}

/* Each translation: blocks are instrumented from the first registration of a block callback on
 * (panda_bridge_wants), whether or not the bridge's tb_trans is registered for other work. */
static unsigned panda_block_gen_want(CPUState *cpu, const TranslationBlock *tb)
{
    unsigned kinds = panda_bridge_wants() & (PANDA_BRIDGE_BLOCK | PANDA_BRIDGE_END);
    unsigned want = 0;

    if (!kinds) {
        return 0;
    }
    /* A TB with an instruction count (record/replay) takes both: the replay split's state passes
     * from a block's end to the next block's start (panda_block_replay_split). */
    if ((kinds & PANDA_BRIDGE_BLOCK) || (tb_cflags(tb) & CF_COUNT_MASK)) {
        want |= PLUGIN_BLOCK_GEN_ENTRY;
    }
    if ((kinds & PANDA_BRIDGE_END) || (tb_cflags(tb) & CF_COUNT_MASK)) {
        want |= PLUGIN_BLOCK_GEN_END;
    }
    panda_block_translate_begin(cpu);
    return want;
}

static const PluginBlockGen panda_block_gen_ops = {
    .want = panda_block_gen_want,
    .gen = panda_block_gen,
};

static void __attribute__((constructor)) panda_block_gen_install(void)
{
    plugin_block_gen = &panda_block_gen_ops;
}


bool panda_is_block_cb_type(int type){
    for (size_t i = 0; i < ARRAY_SIZE(block_cb_types); i++) {
        if ((int) block_cb_types[i] == type) {
            return true;
        }
    }
    return false;
}
