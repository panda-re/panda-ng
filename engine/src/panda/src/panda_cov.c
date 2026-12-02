/*
 * Edge coverage for fuzzing loops: AFL's map[cur ^ prev]++, prev = cur >> 1, over translated
 * blocks, in a byte map in host memory that C (panda_cov_map) and pandare2
 * (Panda.fast_coverage_map) read directly.
 *
 * The scheme is AFL's (the edge hash, the byte counters, a power-of-two map, 64 KiB by default) so
 * that anything that consumes an AFL map can read this one; no AFL code is used.
 *
 * Block id (cur): a hash of the block's physical address (ram_addr of its first instruction),
 * masked to the map. Not its virtual address: a CF_PCREL block (x86_64, aarch64) is one TB for
 * every virtual address that maps its code, translated once, so an id baked in at translation can
 * only be one that all of those addresses share. Physical addresses are the same in every lap of a
 * fast-restore loop (RAM is the snapshot's), so ids are stable within a run of a snapshot. A block
 * not in RAM (code run from a ROM device in I/O mode) falls back to its virtual address.
 *
 * Filter: [lo, hi) on the block's virtual address at translation (hi == 0: every block), e.g.
 * user space only. A filtered block is not instrumented (costs nothing) and doesn't update prev.
 *
 * How a block logs its edge: a QEMU plugin callback (the PANDA bridge,
 * contrib/plugins/panda_plugin_interface.c, registers one per block while coverage is on, with
 * the block's id as its data and no register sync), which runs panda_cov_hit's three lines.
 * It gives the same maps as emitting the update as TCG ops into each block (rehosting/qemu_builder
 * fastsnap's way); the two costs have not been compared.
 *
 * Across a fast restore: prev is execution state and goes back to its value at panda_fast_snap,
 * so every lap's first edge is the same edge. The map is the caller's and a restore leaves it
 * alone: a fuzzer reads a lap's map after the lap and before it restores, then clears it
 * (panda_cov_clear), or keeps it to accumulate coverage over many laps. Rewinding it with the
 * snapshot would count the edges run before the snapshot into every lap.
 *
 * Turning coverage on or off, or changing the filter, flushes the translated code (blocks are
 * instrumented when they are translated): from the main loop with the VM stopped at once,
 * otherwise before the vCPUs run on.
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */
#include "qemu/osdep.h"
#include "qemu/error-report.h"
#include "qemu/cutils.h"
#include "qemu/rcu.h"
#include "qemu/thread.h"
#include "exec/translation-block.h"
#include "exec/tb-flush.h"
#include "exec/translator.h"
#include "tcg/tcg.h"
#include "hw/core/cpu.h"
#include "cpu.h"
#include "panda/proc-provider.h"
#include "system/runstate.h"
#include "panda/plugin.h"
#include "panda/panda_api.h"
#include "panda/panda_qemu_plugin_helpers.h"

#define COV_MAP_MIN (1u << 8)
#define COV_MAP_MAX (1u << 24)

PandaCov panda_cov;
static uint32_t cov_size = PANDA_COV_MAP_DEFAULT;
static uint32_t cov_snap_prev[PANDA_COV_MAX_CPUS];
static bool cov_snap_valid;

/* splitmix64's finalizer: any fixed mix would do, the same address gives the same id every run */
static uint32_t cov_hash(uint64_t key)
{
    uint64_t z = key + 0x9e3779b97f4a7c15ULL;

    z = (z ^ (z >> 30)) * 0xbf58476d1ce4e5b9ULL;
    z = (z ^ (z >> 27)) * 0x94d049bb133111ebULL;
    return (uint32_t)(z ^ (z >> 31));
}

/* Blocks are instrumented when translated: drop the translations made with the old setting. */
static void cov_flush(void)
{
    if (!runstate_is_running()) {
        tb_flush__exclusive_or_serial();
    } else if (first_cpu) {
        queue_tb_flush(first_cpu);
    }
}

int panda_cov_enable(uint32_t map_size, uint64_t lo, uint64_t hi)
{
    if (map_size < COV_MAP_MIN || map_size > COV_MAP_MAX || (map_size & (map_size - 1))) {
        error_report("panda_cov_enable: map size %u is not a power of two in [%u, %u]",
                     map_size, COV_MAP_MIN, COV_MAP_MAX);
        return -1;
    }
    if (panda_cov.map && map_size != cov_size) {
        /* blocks already translated hold the old mask (and, with emitted ops, the pointer) */
        error_report("panda_cov_enable: the map is already %u bytes; its size is fixed once made",
                     cov_size);
        return -1;
    }
    if (!panda_cov.map) {
        cov_size = map_size;
        panda_cov.map = g_malloc0(cov_size);
        panda_cov.mask = cov_size - 1;
    }
    panda_cov.lo = lo;
    panda_cov.hi = hi;
    memset(panda_cov.prev, 0, sizeof(panda_cov.prev));
    panda_cov.on = true;
    panda_bridge_tb_trans_sync();
    cov_flush();
    return 0;
}

void panda_cov_disable(void)
{
    if (panda_cov.on) {
        panda_cov.on = false;
        cov_flush();
    }
}

uint8_t *panda_cov_map(void)
{
    return panda_cov.map;
}

uint32_t panda_cov_map_size(void)
{
    return panda_cov.map ? cov_size : 0;
}

void panda_cov_clear(void)
{
    if (panda_cov.map) {
        memset(panda_cov.map, 0, cov_size);
    }
}

/* At translation (the bridge's tb_trans): should this block log its edge, and with which id? */
bool panda_cov_block(uint32_t *cur)
{
    const DisasContextBase *db = tcg_ctx->plugin_db;
    TranslationBlock *tb = db->tb;
    uint64_t pc = db->pc_first;
    tb_page_addr_t pa;

    if (!panda_cov.on || (panda_cov.hi && (pc < panda_cov.lo || pc >= panda_cov.hi))) {
        return false;
    }
    pa = tb_page_addr0(tb);
    *cur = cov_hash(pa != (tb_page_addr_t)-1 ? pa : pc) & panda_cov.mask;
    return true;
}

/* panda_fast_snap and panda_fast_restore: prev is execution state, the map is not. */
void panda_cov_snap(void)
{
    memcpy(cov_snap_prev, panda_cov.prev, sizeof(cov_snap_prev));
    cov_snap_valid = true;
}

void panda_cov_restore(void)
{
    if (cov_snap_valid) {
        memcpy(panda_cov.prev, cov_snap_prev, sizeof(cov_snap_prev));
    }
}

/*
 * Block-list coverage (panda_cov_blocks_*): which blocks ran, as (address space, start virtual
 * address, size), and optionally which edges (address space, from, to), each recorded once.
 * Independent of the AFL map above: either, both or neither can be on.
 *
 * Like the map, it costs nothing until panda_cov_blocks_enable: blocks are instrumented at
 * translation, only those whose start is in [lo, hi), with one QEMU plugin callback each (no
 * register sync). The callback reads the address the block runs at (a CF_PCREL block is shared by
 * every virtual address that maps its code, and by every process that maps the same file) and the
 * address space (panda_current_asid), and looks the address up in its vCPU's set for that address
 * space: one hash and usually one probe; a miss inserts. An optional single address space filter
 * is one compare.
 *
 * A block is not uninstrumented after its first hit: the same TB runs for other processes (shared
 * libraries) and other addresses, so "seen" is per (asid, address), not per TB.
 *
 * Sets are per vCPU and per address space: each vCPU has a directory of address spaces, and each
 * of those a table of blocks and one of edges, so taking or forgetting one address space's entries
 * costs what that address space holds. The vCPU keeps the address space of its last block, so a
 * block in the same address space finds its table without a directory lookup. Tables are written
 * only by their vCPU, without a lock on lookup. Inserts, growth, new address spaces and
 * panda_cov_blocks_clear take the vCPU's spinlock; a grown or replaced array is freed after an
 * RCU grace period (vCPUs run blocks inside an RCU read section), so panda_cov_blocks_get and
 * _clear may be called from any thread while the guest runs. An entry is published by its second
 * word (a release store, never 0 in a used entry: a block's size, or an edge's inverted target),
 * so a reader never sees half an entry. Address spaces are never removed from a directory; a
 * cleared one points at a shared empty table.
 */

typedef struct CovEntry {
    uint64_t asid, a, b;        /* blocks: a = pc, b = size; edges: a = from, b = to */
} CovEntry;

typedef struct CovSlot {
    uint64_t a, b;              /* blocks: pc, size; edges: from, ~to. b == 0: empty */
} CovSlot;

typedef struct CovTab {
    struct rcu_head rcu;
    uint32_t cap;               /* power of two */
    uint32_t n;
    CovSlot e[];
} CovTab;

typedef struct CovSpace {
    uint64_t asid;
    CovTab *blocks, *edges;
} CovSpace;

typedef struct CovDir {
    struct rcu_head rcu;
    uint32_t cap, n;            /* cap: power of two */
    CovSpace *s[];              /* by asid, open addressing; never removed */
} CovDir;

typedef struct CovVcpu {
    CPUState *cpu;              /* set at this vCPU's first covered block */
    QemuSpin lock;
    CovDir *dir;
    CovSpace *cur;              /* the address space of the last block (this vCPU's thread only) */
    uint64_t prev_pc, prev_asid;
    bool prev_valid;
    uint64_t inserts;
    /* per-process tracking: what this vCPU ran at its last covered block, whether that process is
     * wanted (the filter is per vCPU), and task switches the provider reported */
    uint64_t proc_asid, proc_gen, proc_start;
    int32_t proc_pid;
    bool want;
    uint64_t switch_epoch, proc_epoch;
} CovVcpu;

typedef struct CovBlocksCfg {
    bool on, edges, filter;
    uint64_t lo, hi, asid;
} CovBlocksCfg;

static CovBlocksCfg cov_blk;
static CovVcpu *cov_vcpus[PANDA_COV_MAX_CPUS];
static QemuMutex cov_vcpus_lock;
static bool cov_vcpus_lock_init;
/* every empty set's table until its first insert (one slot, never written, never freed) */
static struct {
    CovTab t;
    CovSlot e[1];
} cov_empty = { .t.cap = 1 };
#define COV_EMPTY (&cov_empty.t)

static inline uint32_t cov_key_hash(uint64_t asid, uint64_t a, uint64_t b)
{
    return cov_hash(asid * 0x9e3779b97f4a7c15ULL ^ a ^ (b * 0xc2b2ae3d27d4eb4fULL));
}

/* Within one address space: the address alone spreads well (a size or edge target rarely
 * differs for the same address). Fibonacci hashing, the high half. */
static inline uint32_t cov_slot_hash(uint64_t a)
{
    return (uint32_t)((a * 0x9e3779b97f4a7c15ULL) >> 32);
}

static CovTab *cov_tab_new(uint32_t cap)
{
    CovTab *t = g_malloc0(sizeof(CovTab) + (size_t)cap * sizeof(CovSlot));
    t->cap = cap;
    return t;
}

static void cov_tab_free(CovTab *t)
{
    if (t != COV_EMPTY) {
        g_free_rcu(t, rcu);
    }
}

/* Lookup on the owner's thread, no lock: only the owner adds entries (clear swaps in another
 * array under the lock, read here through RCU). */
static inline bool cov_tab_has(CovTab *t, uint64_t a, uint64_t b)
{
    uint32_t mask = t->cap - 1;

    for (uint32_t i = cov_slot_hash(a) & mask;; i = (i + 1) & mask) {
        CovSlot *e = &t->e[i];
        uint64_t eb = qatomic_load_acquire(&e->b);
        if (!eb) {
            return false;
        }
        if (e->a == a && eb == b) {
            return true;
        }
    }
}

static void cov_tab_put(CovTab *t, uint64_t a, uint64_t b)
{
    uint32_t mask = t->cap - 1;

    for (uint32_t i = cov_slot_hash(a) & mask;; i = (i + 1) & mask) {
        CovSlot *e = &t->e[i];
        if (!e->b) {
            e->a = a;
            qatomic_store_release(&e->b, b);
            t->n++;
            return;
        }
        if (e->a == a && e->b == b) {
            return;
        }
    }
}

/* The slow path: a first hit (for this vCPU and address space). Under the vCPU's lock. */
static void G_NO_INLINE cov_set_add(CovVcpu *v, CovTab **tp, uint64_t a, uint64_t b)
{
    CovTab *t;

    qemu_spin_lock(&v->lock);
    t = *tp;
    if ((t->n + 1) * 2 > t->cap) {
        CovTab *nt = cov_tab_new(MAX(t->cap * 2, 64));
        for (uint32_t i = 0; i < t->cap; i++) {
            if (t->e[i].b) {
                cov_tab_put(nt, t->e[i].a, t->e[i].b);
            }
        }
        cov_tab_put(nt, a, b);
        qatomic_rcu_set(tp, nt);
        cov_tab_free(t);
    } else {
        cov_tab_put(t, a, b);
    }
    qemu_spin_unlock(&v->lock);
}

static CovSpace *cov_dir_find(CovDir *d, uint64_t asid)
{
    uint32_t mask = d->cap - 1;

    for (uint32_t i = cov_slot_hash(asid) & mask;; i = (i + 1) & mask) {
        CovSpace *s = qatomic_rcu_read(&d->s[i]);
        if (!s || s->asid == asid) {
            return s;
        }
    }
}

static void cov_dir_put(CovDir *d, CovSpace *s)
{
    uint32_t mask = d->cap - 1;
    uint32_t i = cov_slot_hash(s->asid) & mask;

    while (d->s[i]) {
        i = (i + 1) & mask;
    }
    qatomic_rcu_set(&d->s[i], s);
    d->n++;
}

static CovDir *cov_dir_new(uint32_t cap)
{
    CovDir *d = g_malloc0(sizeof(CovDir) + (size_t)cap * sizeof(CovSpace *));
    d->cap = cap;
    return d;
}

/* @asid's sets on @v, made if new (on @v's thread). */
static CovSpace *G_NO_INLINE cov_space(CovVcpu *v, uint64_t asid)
{
    CovDir *d = qatomic_rcu_read(&v->dir);
    CovSpace *s = cov_dir_find(d, asid);

    if (s) {
        return s;
    }
    s = g_new(CovSpace, 1);
    s->asid = asid;
    s->blocks = s->edges = COV_EMPTY;
    qemu_spin_lock(&v->lock);
    d = v->dir;
    if ((d->n + 1) * 2 > d->cap) {
        CovDir *nd = cov_dir_new(d->cap * 2);
        for (uint32_t i = 0; i < d->cap; i++) {
            if (d->s[i]) {
                cov_dir_put(nd, d->s[i]);
            }
        }
        cov_dir_put(nd, s);
        qatomic_rcu_set(&v->dir, nd);
        g_free_rcu(d, rcu);
    } else {
        cov_dir_put(d, s);
    }
    qemu_spin_unlock(&v->lock);
    return s;
}

static CovVcpu *G_NO_INLINE cov_vcpu_new(unsigned idx)
{
    CovVcpu *v;

    qemu_mutex_lock(&cov_vcpus_lock);
    v = cov_vcpus[idx];
    if (!v) {
        v = g_new0(CovVcpu, 1);
        qemu_spin_init(&v->lock);
        v->dir = cov_dir_new(64);
        qatomic_rcu_set(&cov_vcpus[idx], v);
    }
    qemu_mutex_unlock(&cov_vcpus_lock);
    return v;
}

static inline CovVcpu *cov_vcpu(unsigned idx)
{
    CovVcpu *v = qatomic_rcu_read(&cov_vcpus[idx]);

    return likely(v) ? v : cov_vcpu_new(idx);
}

/* The address the current block runs at, read from env without QOM casts. */
static inline uint64_t cov_pc(CPUState *cpu)
{
#if defined(TARGET_I386)
    CPUX86State *env = cpu_env(cpu);
    return env->eip + env->segs[R_CS].base;     /* as x86_cpu_get_pc */
#elif defined(TARGET_ARM)
    CPUARMState *env = cpu_env(cpu);
    return is_a64(env) ? env->pc : env->regs[15];
#else
    return cpu->cc->get_pc(cpu);
#endif
}

/* At translation (the bridge's tb_trans): instrument this block for block-list coverage? */
bool panda_cov_blocks_block(uint32_t *size)
{
    const DisasContextBase *db = tcg_ctx->plugin_db;
    uint64_t pc = db->pc_first;

    if (!cov_blk.on || (cov_blk.hi && (pc < cov_blk.lo || pc >= cov_blk.hi))) {
        return false;
    }
    *size = (uint32_t)(db->pc_next - db->pc_first);
    return true;
}

/* Per-process tracking (panda_cov_procs_*, below) */
static bool cov_procs_on;
static uint64_t cov_procs_gen;
static void cov_proc_enter(CPUState *cpu, CovVcpu *v, uint64_t asid);
static void cov_proc_new_block(CPUState *cpu, uint64_t asid, uint64_t pc);

/* At each run of an instrumented block (a QEMU plugin tb exec callback, no register sync: at a
 * block's start the CPU state in env is the architectural one). */
void panda_cov_blocks_exec(unsigned int cpu_index, void *udata)
{
    CovVcpu *v = cov_vcpu(cpu_index % PANDA_COV_MAX_CPUS);
    CPUState *cpu;
    uint64_t pc, asid, size = (uintptr_t)udata;
    CovSpace *s;

    if (unlikely(!v->cpu)) {
        v->cpu = current_cpu;   /* a thread-local: read once, not at every block */
    }
    cpu = likely(cpu_index < PANDA_COV_MAX_CPUS) ? v->cpu : current_cpu;
    pc = cov_pc(cpu);
    asid = panda_current_asid(cpu);

    if (unlikely(qatomic_read(&cov_procs_on))) {
        /* Another address space, or a task switch, shows at the first covered block after it:
         * the provider's current process is the one running it by then. */
        if (asid != v->proc_asid || v->proc_epoch != v->switch_epoch || v->proc_pid < 0 ||
            v->proc_gen != qatomic_read(&cov_procs_gen)) {
            cov_proc_enter(cpu, v, asid);
        }
        if (!v->want) {
            return;
        }
    }
    if (cov_blk.filter && asid != cov_blk.asid) {
        return;
    }
    if (cov_blk.hi && (pc < cov_blk.lo || pc >= cov_blk.hi)) {
        return;     /* a shared (CF_PCREL) block, running at an address outside the range */
    }
    s = v->cur;
    if (unlikely(!s || s->asid != asid)) {
        s = v->cur = cov_space(v, asid);
    }
    if (!cov_tab_has(qatomic_rcu_read(&s->blocks), pc, size)) {
        cov_set_add(v, &s->blocks, pc, size);
        v->inserts++;
        if (unlikely(cov_procs_on)) {
            cov_proc_new_block(cpu, asid, pc);
        }
    }
    if (cov_blk.edges) {
        if (v->prev_valid && v->prev_asid == asid &&
            !cov_tab_has(qatomic_rcu_read(&s->edges), v->prev_pc, ~pc)) {
            cov_set_add(v, &s->edges, v->prev_pc, ~pc);
            v->inserts++;
        }
        v->prev_pc = pc;
        v->prev_asid = asid;
        v->prev_valid = true;
    }
}

int panda_cov_blocks_enable(uint64_t lo, uint64_t hi, uint32_t flags)
{
    if (!cov_vcpus_lock_init) {
        qemu_mutex_init(&cov_vcpus_lock);
        cov_vcpus_lock_init = true;
    }
    for (unsigned i = 0; i < PANDA_COV_MAX_CPUS; i++) {
        if (cov_vcpus[i]) {
            cov_vcpus[i]->prev_valid = false;
        }
    }
    cov_blk.lo = lo;
    cov_blk.hi = hi;
    cov_blk.edges = flags & PANDA_COV_BLOCKS_EDGES;
    qatomic_set(&cov_blk.on, true);
    panda_bridge_tb_trans_sync();
    cov_flush();
    return 0;
}

void panda_cov_blocks_disable(void)
{
    if (cov_blk.on) {
        qatomic_set(&cov_blk.on, false);
        cov_flush();
    }
}

bool panda_cov_blocks_on(void)
{
    return cov_blk.on;
}

void panda_cov_blocks_filter_asid(bool on, uint64_t asid)
{
    cov_blk.asid = asid;
    qatomic_set(&cov_blk.filter, on);
}

uint64_t panda_cov_blocks_inserts(void)
{
    uint64_t n = 0;

    for (unsigned i = 0; i < PANDA_COV_MAX_CPUS; i++) {
        CovVcpu *v = qatomic_rcu_read(&cov_vcpus[i]);
        if (v) {
            n += qatomic_read(&v->inserts);
        }
    }
    return n;
}

static int cov_entry_cmp(const void *x, const void *y)
{
    const CovEntry *p = x, *q = y;

    if (p->asid != q->asid) {
        return p->asid < q->asid ? -1 : 1;
    }
    if (p->a != q->a) {
        return p->a < q->a ? -1 : 1;
    }
    if (p->b != q->b) {
        return p->b < q->b ? -1 : 1;
    }
    return 0;
}

static void cov_space_append(GArray *all, CovSpace *s, bool edges)
{
    CovTab *t = qatomic_rcu_read(edges ? &s->edges : &s->blocks);

    for (uint32_t j = 0; j < t->cap; j++) {
        CovEntry e;
        uint64_t b = qatomic_load_acquire(&t->e[j].b);
        if (!b) {
            continue;
        }
        e.asid = s->asid;
        e.a = t->e[j].a;
        e.b = edges ? ~b : b;
        g_array_append_val(all, e);
    }
}

/* Every vCPU's entries (of @asid if @one), sorted, without duplicates. */
static CovEntry *cov_collect(bool edges, bool one, uint64_t asid, size_t *count)
{
    GArray *all = g_array_new(false, false, sizeof(CovEntry));
    size_t n = 0;

    RCU_READ_LOCK_GUARD();
    for (unsigned i = 0; i < PANDA_COV_MAX_CPUS; i++) {
        CovVcpu *v = qatomic_rcu_read(&cov_vcpus[i]);
        CovDir *d;
        if (!v) {
            continue;
        }
        d = qatomic_rcu_read(&v->dir);
        if (one) {
            CovSpace *s = cov_dir_find(d, asid);
            if (s) {
                cov_space_append(all, s, edges);
            }
            continue;
        }
        for (uint32_t j = 0; j < d->cap; j++) {
            CovSpace *s = qatomic_rcu_read(&d->s[j]);
            if (s) {
                cov_space_append(all, s, edges);
            }
        }
    }
    if (all->len) {
        CovEntry *e = (CovEntry *)all->data;
        qsort(e, all->len, sizeof(CovEntry), cov_entry_cmp);
        for (size_t i = 0; i < all->len; i++) {
            if (!n || cov_entry_cmp(&e[n - 1], &e[i])) {
                e[n++] = e[i];
            }
        }
    }
    *count = n;
    return (CovEntry *)g_array_free(all, false);
}

size_t panda_cov_blocks_get(PandaCovBlock *out, size_t max, bool one_asid, uint64_t asid)
{
    size_t n;
    CovEntry *e = cov_collect(false, one_asid, asid, &n);

    for (size_t i = 0; i < n && i < max; i++) {
        out[i].asid = e[i].asid;
        out[i].pc = e[i].a;
        out[i].size = (uint32_t)e[i].b;
        out[i].reserved = 0;
    }
    g_free(e);
    return n;
}

size_t panda_cov_edges_get(PandaCovEdge *out, size_t max, bool one_asid, uint64_t asid)
{
    size_t n;
    CovEntry *e = cov_collect(true, one_asid, asid, &n);

    for (size_t i = 0; i < n && i < max; i++) {
        out[i].asid = e[i].asid;
        out[i].from = e[i].a;
        out[i].to = e[i].b;
    }
    g_free(e);
    return n;
}

static void cov_space_clear(CovSpace *s)
{
    CovTab *b = s->blocks, *e = s->edges;

    qatomic_rcu_set(&s->blocks, COV_EMPTY);
    qatomic_rcu_set(&s->edges, COV_EMPTY);
    cov_tab_free(b);
    cov_tab_free(e);
}

/* Forget the blocks and edges of @asid (one_asid) or of all. A block its vCPU is looking up at
 * this moment may be missed once. */
void panda_cov_blocks_clear(bool one_asid, uint64_t asid)
{
    RCU_READ_LOCK_GUARD();
    for (unsigned i = 0; i < PANDA_COV_MAX_CPUS; i++) {
        CovVcpu *v = qatomic_rcu_read(&cov_vcpus[i]);
        CovDir *d;
        if (!v) {
            continue;
        }
        qemu_spin_lock(&v->lock);
        d = v->dir;
        if (one_asid) {
            CovSpace *s = cov_dir_find(d, asid);
            if (s) {
                cov_space_clear(s);
            }
        } else {
            for (uint32_t j = 0; j < d->cap; j++) {
                if (d->s[j]) {
                    cov_space_clear(d->s[j]);
                }
            }
        }
        qemu_spin_unlock(&v->lock);
    }
}

bool panda_cov_blocks_active(void)
{
    return cov_blk.on;
}

/* ---------------------------------------------------------------------------------------------
 * Per-process coverage as drcov (panda_cov_procs_*): see panda_api.h.
 * One record per (address space, owner). Its images (one per file path: lowest base, highest
 * end, as drcov's module table has them) grow from the provider's snapshots, taken only when a new
 * block of the record lies outside all of them (and not on a page already found unmapped).
 * --------------------------------------------------------------------------------------------- */
typedef struct CovProc {
    uint64_t asid, start;
    int32_t pid;
    char name[64];
    bool wanted;
    GArray *imgs;           /* CovImg, sorted by base */
    GHashTable *nomap;      /* pages of blocks outside every image after a snapshot */
    GArray *blocks, *edges; /* CovEntry, taken from the block list at each owner change */
    unsigned snapshots;
} CovProc;

typedef struct CovImg {
    char *path;
    uint64_t base, end;
} CovImg;

static const PandaProcProvider *cov_prov;
static QemuMutex cov_procs_lock;
static bool cov_procs_lock_init;
static GHashTable *cov_live;            /* CovProc by (asid, pid, start): not ended */
static GHashTable *cov_owner;           /* asid -> the CovProc whose blocks the block list holds */
static GPtrArray *cov_done;             /* CovProc, ended, with blocks */
static char **cov_want;                 /* NULL: every process */
static uint64_t cov_switches, cov_snapshots;

int panda_proc_provider_register(const PandaProcProvider *p)
{
    if (cov_prov && cov_prov != p) {
        return -1;
    }
    cov_prov = p;
    return 0;
}

void panda_proc_provider_unregister(const PandaProcProvider *p)
{
    if (cov_prov == p) {
        panda_cov_procs_stop();
        cov_prov = NULL;
    }
}

void panda_proc_task_switched(CPUState *cpu)
{
    if (qatomic_read(&cov_procs_on)) {
        cov_vcpu(cpu->cpu_index % PANDA_COV_MAX_CPUS)->switch_epoch++;
    }
}

static guint cov_proc_hash(gconstpointer p)
{
    const CovProc *r = p;
    return cov_key_hash(r->asid, r->start, (uint32_t)r->pid);
}

static gboolean cov_proc_equal(gconstpointer a, gconstpointer b)
{
    const CovProc *x = a, *y = b;
    return x->asid == y->asid && x->pid == y->pid && x->start == y->start;
}

static bool cov_wanted(const char *name)
{
    if (!cov_want) {
        return true;
    }
    for (char **w = cov_want; *w; w++) {
        if (!strcmp(name, *w) || (strlen(*w) > 15 && !strncmp(name, *w, 15) && strlen(name) == 15)) {
            return true;
        }
    }
    return false;
}

static void cov_proc_free(gpointer p)
{
    CovProc *r = p;

    for (guint i = 0; i < r->imgs->len; i++) {
        g_free(g_array_index(r->imgs, CovImg, i).path);
    }
    g_array_free(r->imgs, true);
    g_hash_table_destroy(r->nomap);
    g_array_free(r->blocks, true);
    g_array_free(r->edges, true);
    g_free(r);
}

/* The block list's entries of @r's address space are @r's: move them into @r (or drop them if
 * @r is not wanted). Each vCPU's sets of that address space are swapped out under its lock, so a
 * block a vCPU inserts meanwhile is either moved or stays. Under cov_procs_lock. */
static void cov_proc_flush(CovProc *r)
{
    GArray *all[2] = { r->blocks, r->edges };

    RCU_READ_LOCK_GUARD();
    for (unsigned i = 0; i < PANDA_COV_MAX_CPUS; i++) {
        CovVcpu *v = qatomic_rcu_read(&cov_vcpus[i]);
        CovTab *t[2];
        CovSpace *s;
        if (!v) {
            continue;
        }
        qemu_spin_lock(&v->lock);
        s = cov_dir_find(v->dir, r->asid);
        if (!s) {
            qemu_spin_unlock(&v->lock);
            continue;
        }
        t[0] = s->blocks;
        t[1] = s->edges;
        qatomic_rcu_set(&s->blocks, COV_EMPTY);
        qatomic_rcu_set(&s->edges, COV_EMPTY);
        qemu_spin_unlock(&v->lock);
        for (int k = 0; k < 2; k++) {
            if (r->wanted) {
                for (uint32_t j = 0; j < t[k]->cap; j++) {
                    uint64_t b = t[k]->e[j].b;
                    if (b) {
                        CovEntry e = { r->asid, t[k]->e[j].a, k ? ~b : b };
                        g_array_append_val(all[k], e);
                    }
                }
            }
            cov_tab_free(t[k]);
        }
    }
}

/* @r ended (its program was replaced, or the records are being written). Under the lock. */
static void cov_proc_end(CovProc *r)
{
    if (g_hash_table_lookup(cov_owner, &r->asid) == r) {
        cov_proc_flush(r);
        g_hash_table_remove(cov_owner, &r->asid);
    }
    g_hash_table_remove(cov_live, r);
    if (r->blocks->len) {
        g_ptr_array_add(cov_done, r);
    } else {
        cov_proc_free(r);
    }
}

static void cov_proc_enter(CPUState *cpu, CovVcpu *v, uint64_t asid)
{
    int32_t pid;
    uint64_t start;
    char name[64] = "?";
    CovProc *r, probe;
    uint64_t gen = qatomic_read(&cov_procs_gen);

    v->proc_epoch = v->switch_epoch;
    if (!cov_prov->current_key(cpu, &pid, &start)) {
        /* not known (yet): blocks stay with the address space's owner, if any */
        v->proc_asid = asid;
        v->proc_gen = gen;
        v->proc_pid = -1;
        v->want = !cov_want;
        return;
    }
    if (asid == v->proc_asid && gen == v->proc_gen && pid == v->proc_pid && start == v->proc_start) {
        return;     /* switched back to the same process (another thread, or a kernel thread) */
    }
    v->proc_asid = asid;
    v->proc_gen = gen;
    v->proc_pid = pid;
    v->proc_start = start;
    if (cov_prov->current_name) {
        cov_prov->current_name(cpu, name, sizeof(name));
    }
    qemu_mutex_lock(&cov_procs_lock);
    cov_switches++;
    r = g_hash_table_lookup(cov_owner, &asid);
    if (!r || r->pid != pid || r->start != start) {
        /* Another owner: a reused page table, a vfork child (or its parent again), a CLONE_VM
         * process. The blocks so far are the earlier owner's. */
        if (r) {
            cov_proc_flush(r);
        }
        probe.asid = asid;
        probe.pid = pid;
        probe.start = start;
        r = g_hash_table_lookup(cov_live, &probe);
        if (!r) {
            r = g_new0(CovProc, 1);
            r->asid = asid;
            r->pid = pid;
            r->start = start;
            r->imgs = g_array_new(false, false, sizeof(CovImg));
            r->nomap = g_hash_table_new_full(g_int64_hash, g_int64_equal, g_free, NULL);
            r->blocks = g_array_new(false, false, sizeof(CovEntry));
            r->edges = g_array_new(false, false, sizeof(CovEntry));
            pstrcpy(r->name, sizeof(r->name), name);
            r->wanted = cov_wanted(name);
            g_hash_table_add(cov_live, r);
        }
        g_hash_table_replace(cov_owner, &r->asid, r);
    }
    if (strcmp(r->name, name)) {
        pstrcpy(r->name, sizeof(r->name), name);     /* renamed (prctl) */
        r->wanted = r->wanted || cov_wanted(name);
    }
    v->want = r->wanted;
    qemu_mutex_unlock(&cov_procs_lock);
}

void panda_proc_program_started(CPUState *cpu)
{
    uint64_t asid, start;
    int32_t pid;
    CovProc *r, probe;
    CovVcpu *v;

    if (!qatomic_read(&cov_procs_on) || !cov_prov->current_key(cpu, &pid, &start)) {
        return;
    }
    asid = panda_current_asid(cpu);
    v = cov_vcpu(cpu->cpu_index % PANDA_COV_MAX_CPUS);
    qemu_mutex_lock(&cov_procs_lock);
    /* The new program's address space may be a freed one again, even one this process had
     * before: whatever it held belongs to earlier records. */
    r = g_hash_table_lookup(cov_owner, &asid);
    if (r) {
        cov_proc_end(r);
    }
    probe.asid = asid;
    probe.pid = pid;
    probe.start = start;
    r = g_hash_table_lookup(cov_live, &probe);
    if (r) {
        cov_proc_end(r);
    }
    qemu_mutex_unlock(&cov_procs_lock);
    v->proc_pid = -1;       /* enter again at the program's first covered block */
}

static int cov_img_find(GArray *imgs, uint64_t pc)
{
    int lo = 0, hi = (int)imgs->len - 1;

    while (lo <= hi) {
        int mid = (lo + hi) / 2;
        CovImg *m = &g_array_index(imgs, CovImg, mid);
        if (pc < m->base) {
            hi = mid - 1;
        } else if (pc >= m->end) {
            lo = mid + 1;
        } else {
            return mid;
        }
    }
    return -1;
}

static gint cov_img_cmp(gconstpointer a, gconstpointer b)
{
    const CovImg *x = a, *y = b;
    return x->base < y->base ? -1 : x->base > y->base;
}

/* Merge a snapshot into @r's images (per path: lowest base, highest end over all snapshots). */
static void cov_proc_snapshot(CPUState *cpu, CovProc *r)
{
    uint32_t n = 0;
    PandaProcImage *a = cov_prov->current_images ? cov_prov->current_images(cpu, &n) : NULL;

    r->snapshots++;
    cov_snapshots++;
    for (uint32_t i = 0; i < n; i++) {
        guint j;
        if (!a[i].path || a[i].path[0] != '/') {
            continue;
        }
        for (j = 0; j < r->imgs->len; j++) {
            CovImg *m = &g_array_index(r->imgs, CovImg, j);
            if (!strcmp(m->path, a[i].path)) {
                m->base = MIN(m->base, a[i].base);
                m->end = MAX(m->end, a[i].end);
                break;
            }
        }
        if (j == r->imgs->len) {
            CovImg m = { g_strdup(a[i].path), a[i].base, a[i].end };
            g_array_append_val(r->imgs, m);
        }
    }
    g_array_sort(r->imgs, cov_img_cmp);
    if (a) {
        cov_prov->free_images(a, n);
    }
}

static void cov_proc_new_block(CPUState *cpu, uint64_t asid, uint64_t pc)
{
    CovProc *r;
    uint64_t page = pc & ~(uint64_t)0xfff;

    qemu_mutex_lock(&cov_procs_lock);
    r = g_hash_table_lookup(cov_owner, &asid);
    if (r && r->wanted && cov_img_find(r->imgs, pc) < 0 && !g_hash_table_contains(r->nomap, &page)) {
        cov_proc_snapshot(cpu, r);
        if (cov_img_find(r->imgs, pc) < 0) {
            uint64_t *k = g_new(uint64_t, 1);
            *k = page;
            g_hash_table_add(r->nomap, k);
        }
    }
    qemu_mutex_unlock(&cov_procs_lock);
}

int panda_cov_procs_start(uint64_t lo, uint64_t hi, uint32_t flags, const char *names)
{
    if (!cov_prov) {
        return -1;
    }
    if (!cov_procs_lock_init) {
        qemu_mutex_init(&cov_procs_lock);
        cov_procs_lock_init = true;
    }
    qemu_mutex_lock(&cov_procs_lock);
    if (!cov_live) {
        cov_live = g_hash_table_new(cov_proc_hash, cov_proc_equal);
        cov_owner = g_hash_table_new(g_int64_hash, g_int64_equal);
        cov_done = g_ptr_array_new();
    }
    g_strfreev(cov_want);
    cov_want = names ? g_strsplit(names, ",", -1) : NULL;
    qatomic_inc(&cov_procs_gen);
    qemu_mutex_unlock(&cov_procs_lock);
    if (panda_cov_blocks_enable(lo, hi, flags)) {
        return -1;
    }
    qatomic_set(&cov_procs_on, true);
    if (cov_prov->watch) {
        cov_prov->watch(true);
    }
    return 0;
}

static void cov_procs_end_all(void)
{
    GList *l = g_hash_table_get_keys(cov_live);

    for (GList *i = l; i; i = i->next) {
        cov_proc_end(i->data);
    }
    g_list_free(l);
}

void panda_cov_procs_reset(void)
{
    if (!cov_live) {
        return;
    }
    qemu_mutex_lock(&cov_procs_lock);
    cov_procs_end_all();
    qatomic_inc(&cov_procs_gen);
    qemu_mutex_unlock(&cov_procs_lock);
}

void panda_cov_procs_stop(void)
{
    if (qatomic_read(&cov_procs_on) && cov_prov && cov_prov->watch) {
        cov_prov->watch(false);
    }
    qatomic_set(&cov_procs_on, false);
    panda_cov_blocks_disable();
}

static void cov_json_str(FILE *f, const char *s)
{
    fputc('"', f);
    for (; *s; s++) {
        unsigned char c = *s;
        if (c == '"' || c == '\\') {
            fprintf(f, "\\%c", c);
        } else if (c < 0x20) {
            fprintf(f, "\\u%04x", c);
        } else {
            fputc(c, f);
        }
    }
    fputc('"', f);
}

/* Sort @a's entries and drop repeats (an owner that ran again was flushed more than once). */
static void cov_dedup(GArray *a)
{
    CovEntry *e = (CovEntry *)a->data;
    guint n = 0;

    qsort(e, a->len, sizeof(CovEntry), cov_entry_cmp);
    for (guint i = 0; i < a->len; i++) {
        if (!n || cov_entry_cmp(&e[n - 1], &e[i])) {
            e[n++] = e[i];
        }
    }
    g_array_set_size(a, n);
}

static int cov_proc_write(CovProc *r, const char *dir, const char *stem, size_t *unmapped)
{
    g_autofree char *path = g_strdup_printf("%s/%s.drcov", dir, stem);
    FILE *f = fopen(path, "wb");
    size_t nrec = 0;
    uint8_t *recs = g_malloc(r->blocks->len * 8 + 1);

    if (!f) {
        g_free(recs);
        return -1;
    }
    *unmapped = 0;
    for (size_t i = 0; i < r->blocks->len; i++) {
        CovEntry *b = &g_array_index(r->blocks, CovEntry, i);
        uint64_t pc = b->a;
        int m = cov_img_find(r->imgs, pc);
        uint64_t off;
        uint16_t sz = MIN(b->b, 0xffff), id = m;
        if (m < 0 || (off = pc - g_array_index(r->imgs, CovImg, m).base) > 0xffffffffULL) {
            (*unmapped)++;
            continue;
        }
        stl_le_p(recs + nrec * 8, (uint32_t)off);
        stw_le_p(recs + nrec * 8 + 4, sz);
        stw_le_p(recs + nrec * 8 + 6, id);
        nrec++;
    }
    fprintf(f, "DRCOV VERSION: 2\nDRCOV FLAVOR: drcov\nModule Table: version 2, count %u\n"
            "Columns: id, base, end, entry, checksum, timestamp, path\n", r->imgs->len);
    for (guint i = 0; i < r->imgs->len; i++) {
        CovImg *m = &g_array_index(r->imgs, CovImg, i);
        fprintf(f, "%3u, 0x%016" PRIx64 ", 0x%016" PRIx64 ", 0x0000000000000000, 0x00000000, "
                "0x00000000, %s\n", i, m->base, m->end, m->path);
    }
    fprintf(f, "BB Table: %zu bbs\n", nrec);
    fwrite(recs, 8, nrec, f);
    g_free(recs);
    if (fclose(f)) {
        return -1;
    }
    if (cov_blk.edges) {
        g_autofree char *ep = g_strdup_printf("%s/%s.edges.csv", dir, stem);
        f = fopen(ep, "w");
        if (!f) {
            return -1;
        }
        fputs("src_module,src_offset,dst_module,dst_offset\n", f);
        for (size_t i = 0; i < r->edges->len; i++) {
            CovEntry *ed = &g_array_index(r->edges, CovEntry, i);
            uint64_t pcs[2] = { ed->a, ed->b };
            for (int k = 0; k < 2; k++) {
                int m = cov_img_find(r->imgs, pcs[k]);
                if (m < 0) {
                    fprintf(f, ",0x%" PRIx64 "%s", pcs[k], k ? "\n" : ",");
                } else {
                    CovImg *im = &g_array_index(r->imgs, CovImg, m);
                    const char *b = strrchr(im->path, '/');
                    fprintf(f, "%s,0x%" PRIx64 "%s", b ? b + 1 : im->path, pcs[k] - im->base,
                            k ? "\n" : ",");
                }
            }
        }
        if (fclose(f)) {
            return -1;
        }
    }
    return 0;
}

int panda_cov_procs_write(const char *outdir)
{
    g_autofree char *sp = g_strdup_printf("%s/summary.json", outdir);
    GHashTable *count;
    FILE *s;
    int n = 0, err = 0;
    size_t stray;

    if (!cov_live || g_mkdir_with_parents(outdir, 0755)) {
        return -1;
    }
    qemu_mutex_lock(&cov_procs_lock);
    cov_procs_end_all();
    stray = panda_cov_blocks_get(NULL, 0, false, 0);
    s = fopen(sp, "w");
    if (!s) {
        qemu_mutex_unlock(&cov_procs_lock);
        return -1;
    }
    fprintf(s, "{\"switches\": %" PRIu64 ", \"map_snapshots\": %" PRIu64 ", \"stray_blocks\": %zu, "
            "\"processes\": [", cov_switches, cov_snapshots, stray);
    count = g_hash_table_new_full(g_str_hash, g_str_equal, g_free, NULL);
    for (guint i = 0; i < cov_done->len; i++) {
        CovProc *r = g_ptr_array_index(cov_done, i);
        g_autofree char *safe = g_strdelimit(g_strdup(r->name), "/", '_');
        g_autofree char *k = g_strdup_printf("%s-%d", safe, r->pid);
        guint c = GPOINTER_TO_UINT(g_hash_table_lookup(count, k));
        g_autofree char *stem = g_strdup_printf("%s-%u", k, c);
        size_t unmapped = 0;
        g_hash_table_insert(count, g_strdup(k), GUINT_TO_POINTER(c + 1));
        cov_dedup(r->blocks);
        cov_dedup(r->edges);
        if (cov_proc_write(r, outdir, stem, &unmapped)) {
            err = 1;
        }
        fprintf(s, "%s\n {\"name\": ", n ? "," : "");
        cov_json_str(s, r->name);
        fprintf(s, ", \"pid\": %d, \"start_time\": %" PRIu64 ", \"asid\": \"0x%" PRIx64 "\", "
                "\"blocks\": %zu, \"edges\": %zu, \"unmapped\": %zu, "
                "\"modules\": %u, \"snapshots\": [%u]", r->pid, r->start, r->asid,
                (size_t)r->blocks->len, (size_t)r->edges->len, unmapped, r->imgs->len, r->snapshots);
        fputs(", \"file\": ", s);
        g_autofree char *fn = g_strdup_printf("%s.drcov", stem);
        cov_json_str(s, fn);
        fputc('}', s);
        n++;
        cov_proc_free(r);
    }
    fputs("]}\n", s);
    g_hash_table_destroy(count);
    g_ptr_array_set_size(cov_done, 0);
    cov_switches = cov_snapshots = 0;
    qemu_mutex_unlock(&cov_procs_lock);
    if (fclose(s) || err) {
        return -1;
    }
    return n;
}
