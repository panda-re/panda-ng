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
#include "tcg/tcg-op.h"
#include "accel/tcg/cpu-ops.h"
#include "qemu/main-loop.h"
#include "hw/core/cpu.h"
#include "cpu.h"
#include "panda/proc-provider.h"
#include "panda-proc-int.h"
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

/* Nothing is dropped or flushed: blocks translated with the callback stay, and their call is
 * behind an inline gate that shuts at the first call that finds coverage off (the bridge's
 * cov_exec), which writes nothing to the map. */
void panda_cov_disable(void)
{
    if (panda_cov.on) {
        qatomic_set_mb(&panda_cov.on, false);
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

static void cov_rings_restored(void);

void panda_cov_restore(void)
{
    cov_rings_restored();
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

/*
 * One context's sets on one vCPU. The context is the address space (panda_current_asid), or, with
 * per-process tracking, the process record (CovProc.id: the process key, not its address space).
 */
typedef struct CovSpace {
    uint64_t id;                /* the context */
    uint64_t tag;               /* the inline dedup's context tag; renewed when the sets are emptied */
    CovTab *blocks, *edges;
    bool ended;                 /* its process record ended: nothing more is added (cov_set_add) */
} CovSpace;

typedef struct CovDir {
    struct rcu_head rcu;
    uint32_t cap, n;            /* cap: power of two */
    CovSpace *s[];              /* by id, open addressing; never removed */
} CovDir;

/*
 * Per-process tracking, per vCPU: the process the vCPU runs, resolved from the provider's key at
 * the first covered block after a task switch or program start (never per block), and the
 * filter's verdict for it. The inline path reads neither: they decide the context (ctx, so the
 * dedup tag) and whether it records, once per resolve.
 */
typedef struct CovVcpuProc {
    int32_t pid;                /* -1: not known (resolved again at the next covered block) */
    uint64_t start;
    uint64_t ctx;               /* the record's id (CovProc.id), or COV_CTX_NONE */
    uint64_t gen, epoch;        /* cov_procs_gen and switch_epoch when resolved */
    bool want;                  /* the process is to be recorded */
} CovVcpuProc;
/* the context of a vCPU whose process is not known: it records nothing */
#define COV_CTX_NONE  (~0ULL)
#define COV_CTX_PROC  (1ULL << 63)
static bool cov_procs_on;
static QemuMutex cov_procs_lock;
static GHashTable *cov_byid;            /* CovProc.id -> CovProc, not ended */

typedef struct CovVcpu {
    CPUState *cpu;              /* set at this vCPU's first covered block */
    QemuSpin lock;
    CovDir *dir;
    CovSpace *cur;              /* the context of the last block (this vCPU's thread only) */
    uint64_t prev_pc, prev_ctx;
    bool prev_valid;
    uint64_t inserts;
    CovVcpuProc proc;           /* per-process tracking: the process this vCPU runs */
    uint64_t switch_epoch;      /* task switches the provider reported */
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

static uint64_t cov_tag_ctr;
/* An unwanted context's tag: its space's, with the top bit flipped, so a key pc ^ tag of one never
 * equals a key of the other for another canonical pc (a pc and pc ^ 2 can both be blocks). */
#define COV_TAG_UNWANTED (1ULL << 63)

/* A context tag no earlier context had (odd multiples spread the bits; never 0). */
static uint64_t cov_tag_new(void)
{
    return (qatomic_fetch_inc(&cov_tag_ctr) * 2 + 1) * 0x9e3779b97f4a7c15ULL;
}

static void cov_rings_force(const CovSpace *only, int why);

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

/* The slow path: a first hit (for this vCPU and context), added to the set at @tp of @s under the
 * vCPU's lock. False if @s's process record ended (cov_proc_flush), which may happen on another
 * thread between the caller's resolve and here: the caller then resolves again and adds it to the
 * vCPU's next record. */
static bool G_NO_INLINE cov_set_add(CovVcpu *v, CovSpace *s, CovTab **tp, uint64_t a, uint64_t b)
{
    CovTab *t;

    qemu_spin_lock(&v->lock);
    if (unlikely(s->ended)) {
        qemu_spin_unlock(&v->lock);
        return false;
    }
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
    return true;
}

static CovSpace *cov_dir_find(CovDir *d, uint64_t id)
{
    uint32_t mask = d->cap - 1;

    for (uint32_t i = cov_slot_hash(id) & mask;; i = (i + 1) & mask) {
        CovSpace *s = qatomic_rcu_read(&d->s[i]);
        if (!s || s->id == id) {
            return s;
        }
    }
}

static void cov_dir_put(CovDir *d, CovSpace *s)
{
    uint32_t mask = d->cap - 1;
    uint32_t i = cov_slot_hash(s->id) & mask;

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

/* Context @id's sets on @v, made if new (on @v's thread). */
static CovSpace *G_NO_INLINE cov_space(CovVcpu *v, uint64_t id)
{
    CovDir *d = qatomic_rcu_read(&v->dir);
    CovSpace *s = cov_dir_find(d, id);
    bool proc;

    if (s) {
        return s;
    }
    s = g_new(CovSpace, 1);
    s->id = id;
    s->tag = cov_tag_new();
    s->blocks = s->edges = COV_EMPTY;
    s->ended = false;
    /* a process record's: made under cov_procs_lock, so a record that ended before (its vCPU had
     * resolved to it just before that) gets an ended space, and one that ends after finds it */
    proc = (id & COV_CTX_PROC) && id != COV_CTX_NONE && qatomic_read(&cov_procs_on);
    if (proc) {
        qemu_mutex_lock(&cov_procs_lock);
        s->ended = !g_hash_table_contains(cov_byid, &id);
    }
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
    if (proc) {
        qemu_mutex_unlock(&cov_procs_lock);
    }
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

/*
 * Whether @cpu runs firmware below the guest OS, whose fetches are not translated by the OS's
 * page tables: riscv M-mode (OpenSBI, entered by the kernel's SBI calls). Its addresses are
 * physical, not addresses in the address space the vCPU is in, and they would land in the user
 * range (OpenSBI is at 0x80000000) and in whichever process made the call. SBI calls are frequent
 * with several vCPUs (IPIs, remote fences). The block's mode is the vCPU's at translation.
 */
static inline bool cov_firmware_mode(CPUState *cpu)
{
#if defined(TARGET_RISCV)
    return ((CPURISCVState *)cpu_env(cpu))->priv == PRV_M;
#else
    return false;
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
    if (cov_firmware_mode(current_cpu)) {
        return false;
    }
    *size = (uint32_t)(db->pc_next - db->pc_first);
    return true;
}

/* Per-process tracking (panda_cov_procs_*, below) */
/*
 * The inline path (block lists without edges): no call per block. At its start, a block runs a few
 * TCG ops (cov_gen) that append {pc, size} to its vCPU's buffer, and call cov_ring_slow only when
 * the buffer is full or a context change is pending. The vCPU keeps no per-block context: its
 * buffer only ever holds blocks of one context (address space, and process when tracking them),
 * because whatever may change the context drains the buffer into that context's sets first and
 * makes the next block take the slow path, which resolves the new context:
 *   - a guest write that changes panda_current_asid (panda_cov_asid_changing, before the write),
 *     unless processes are tracked (the context is then the process, whatever its address space);
 *   - a task switch or program start from the process provider;
 *   - the VM starting again (a snapshot load), a clear, an owner change, a reset.
 * Draining is the old per-block work (the set lookup, insert, image snapshot), done for a buffer
 * at a time, on the vCPU's thread (or, with the vCPU stopped, on the caller's).
 *
 * Optional dedup before the append (on unless PANDA_COV_DEDUP=0): each TB gets a slot in its
 * vCPU's seen array (by translation order, so slots are reused), holding pc ^ tag of the last run
 * the vCPU appended; a block whose slot matches is already in the current context's set (or
 * pending in the buffer), and costs a load, compare and branch. The tag is the context's
 * (CovSpace.tag, renewed whenever that address space's sets are emptied or moved, or a fresh one
 * while a context change is pending), so a slot never matches across contexts. The pc is in the
 * key because every x86_64/aarch64 TB is CF_PCREL and runs at many addresses.
 */
#define COV_RING_N  (1u << 16)  /* buffer entries per vCPU (16 bytes each: 1 MiB) */
#define COV_SEEN_N  (1u << 16)  /* dedup slots per vCPU (8 bytes each) */
#ifndef COV_ESEEN_BITS
#define COV_ESEEN_BITS 18     /* edges: dedup slots per vCPU (16 bytes each: 4 MiB, touched as used) */
#endif
#define COV_ESEEN_N (1u << COV_ESEEN_BITS)
#define COV_NOPREV  (~0ULL)     /* no previous block (an edge from it is never recorded) */

typedef struct CovRing {
    /* read and written by the generated code: */
    uint64_t cur;               /* CovSlot *: the next free entry */
    uint64_t end;               /* CovSlot *: where the slow path is taken (base: a resync) */
    uint64_t tag;               /* the context's dedup tag */
    uint64_t *seen;             /* COV_SEEN_N keys (pc ^ tag) */
    uint64_t prev;              /* edges: the previous block's pc in this context (COV_NOPREV: none) */
    CovSlot *eseen;             /* edges: COV_ESEEN_N slots {pc ^ tag, prev} (cov_eslot), or NULL */
    /* the rest only in C */
    uint64_t wprev, wctx;       /* edges: prev and context when the last recording context was left */
    CovSlot *base, *lim;
    int resync;                 /* resolve the context again at the next block */
    bool init, record;          /* record: the context's blocks are wanted */
    bool direct;                /* each miss is recorded at once (per-process tracking) */
    uint64_t ctx;               /* the context's id (CovSpace.id) */
    CovSpace *space;
    CovVcpu *v;
    CPUState *cpu;
    uint64_t stale;             /* full-buffer drains whose asid was not the context's (no procs) */
    uint64_t execs;             /* PANDA_COV_DEBUG: covered blocks run (counted by the ops) */
    QemuMutex lock;             /* draining and resolving */
} QEMU_ALIGNED(256) CovRing;

QEMU_BUILD_BUG_ON(sizeof(CovRing) != 256);

static CovRing cov_rings[PANDA_COV_MAX_CPUS];

/* PANDA_COV_DEBUG counters, per vCPU (written on its thread, or with it stopped) */
enum { COV_F_ASID, COV_F_TASK, COV_F_PROG, COV_F_VM, COV_F_OWNER, COV_F_OTHER, COV_F_N };
typedef struct CovStats {
    uint64_t slow;              /* helper calls */
    uint64_t drains;            /* non-empty drains */
    uint64_t misses;            /* dedup misses: entries appended (and drained) */
    uint64_t dups;              /* misses whose block the context's set already had */
    uint64_t force[COV_F_N];    /* context resolves forced, by cause */
} CovStats;
static CovStats cov_stats[PANDA_COV_MAX_CPUS];
static bool cov_dbg;
static bool cov_inline;         /* translated blocks use the rings (set at enable) */
static bool cov_dedup_on;
/*
 * With per-process tracking, a block is recorded when it runs (at a dedup miss, through the
 * helper), not appended: recording a block outside the process's known images takes a snapshot
 * of its mappings, and by the time a buffer is drained at a context change the process may have
 * exited or replaced its program (its mappings are gone). Without tracking, blocks are appended.
 */
static bool cov_procs_inline;
static inline bool cov_ring_direct(void)
{
    return qatomic_read(&cov_procs_inline);
}
static uint32_t cov_tb_seq;
static bool cov_vmstate_on;
bool panda_cov_watch_asid;

static void cov_proc_new_block(CPUState *cpu, uint64_t ctx, uint64_t pc);
static uint64_t cov_procs_gen;
static void cov_proc_enter(CPUState *cpu, CovVcpu *v);

/* The vCPU's process is to be resolved again (a task switch, a program start, a restart). */
static inline bool cov_proc_stale(CovVcpu *v)
{
    return v->proc.epoch != v->switch_epoch || v->proc.pid < 0 ||
           v->proc.gen != qatomic_read(&cov_procs_gen);
}

/* Make @r resolve its context at its next block. Any thread. */
static void cov_ring_force(CovRing *r, int why)
{
    if (unlikely(cov_dbg)) {
        qatomic_inc(&cov_stats[r - cov_rings].force[why]);
    }
    qatomic_set(&r->resync, 1);
    qatomic_set(&r->tag, cov_tag_new());
    smp_mb();
    qatomic_set(&r->end, (uint64_t)(uintptr_t)r->base);
}

/* Force every ring (whose context is @only, if set; not the caller's own then). */
static void cov_rings_force(const CovSpace *only, int why)
{
    for (unsigned i = 0; i < PANDA_COV_MAX_CPUS; i++) {
        CovRing *r = &cov_rings[i];
        if (!qatomic_load_acquire(&r->init)) {
            continue;
        }
        if (only && (qatomic_read(&r->space) != only || r->cpu == current_cpu)) {
            continue;
        }
        cov_ring_force(r, why);
    }
}

/* Record @r's entries in its context's set and empty it. Under r->lock. True if the context's
 * process record ended meanwhile (the entries from there on are dropped; see cov_ring_slow). */
static bool cov_ring_drain(CovRing *r)
{
    CovSlot *e = r->base, *end = (CovSlot *)(uintptr_t)qatomic_read(&r->cur);
    bool ended = false;

    if (e == end) {
        return false;
    }
    if (unlikely(cov_dbg)) {
        CovStats *st = &cov_stats[r - cov_rings];
        st->drains++;
        st->misses += end - e;
    }
    if (r->record && r->space) {
        CovSpace *s = r->space;
        CovVcpu *v = r->v;
        bool procs = qatomic_read(&cov_procs_on);
        RCU_READ_LOCK_GUARD();
        for (; e < end; e++) {
            uint64_t pc = e->a, size = e->b;
            if (cov_blk.hi && (pc < cov_blk.lo || pc >= cov_blk.hi)) {
                continue;   /* a shared (CF_PCREL) block, run at an address outside the range */
            }
            if (!cov_tab_has(qatomic_rcu_read(&s->blocks), pc, size)) {
                if (!cov_set_add(v, s, &s->blocks, pc, size)) {
                    ended = true;
                    break;
                }
                qatomic_set(&v->inserts, v->inserts + 1);
                if (unlikely(procs)) {
                    cov_proc_new_block(r->cpu, r->ctx, pc);
                }
            } else if (unlikely(cov_dbg)) {
                cov_stats[r - cov_rings].dups++;
            }
        }
    }
    qatomic_set(&r->cur, (uint64_t)(uintptr_t)r->base);
    return ended;
}

/* The vCPU's context now. On its thread, under r->lock, with the buffer empty. */
static void cov_ring_resolve(CovRing *r)
{
    CPUState *cpu = r->cpu;
    CovVcpu *v = r->v;
    uint64_t asid = panda_current_asid(cpu), ctx = asid;
    bool rec = qatomic_read(&cov_blk.on);

    if (r->record) {
        r->wprev = r->prev;     /* the context being left recorded: its last block */
        r->wctx = r->ctx;
    }
    if (qatomic_read(&cov_procs_on)) {
        /* the context is the process, whatever its address space id */
        if (cov_proc_stale(v)) {
            cov_proc_enter(cpu, v);
        }
        ctx = v->proc.ctx;
        rec = rec && v->proc.want;
    }
    if (cov_blk.filter && asid != cov_blk.asid) {
        rec = false;
    }
    if (!v->cur || v->cur->id != ctx) {
        v->cur = cov_space(v, ctx);
    }
    r->ctx = ctx;
    r->direct = cov_ring_direct();
    qatomic_set(&r->space, v->cur);
    r->record = rec;
    /* an edge crosses a context change only within one context, as on the callback path */
    r->prev = rec && ctx == r->wctx ? r->wprev : COV_NOPREV;
    /* an unwanted context has its own tag: its blocks are appended once, then dropped */
    qatomic_set(&r->tag, qatomic_read(&v->cur->tag) ^ (rec ? 0 : COV_TAG_UNWANTED));
}

/* @cpu's ring, made at enable for every vCPU (the generated code reads its seen array). */
static void G_NO_INLINE cov_ring_init(CovRing *r, CPUState *cpu)
{
    unsigned idx = r - cov_rings;
    CovVcpu *v = cov_vcpu(idx);

    qemu_mutex_lock(&cov_vcpus_lock);
    if (!r->init) {
        if (cpu->cpu_index >= PANDA_COV_MAX_CPUS) {
            warn_report("block coverage: vCPU %d shares a buffer with vCPU %d",
                        cpu->cpu_index, idx);
        }
        qemu_mutex_init(&r->lock);
        r->base = g_new(CovSlot, COV_RING_N);
        r->lim = r->base + COV_RING_N;
        r->seen = g_new0(uint64_t, COV_SEEN_N);
        r->cpu = cpu;
        r->v = v;
        r->cur = (uint64_t)(uintptr_t)r->base;
        r->resync = 1;
        r->tag = cov_tag_new();
        r->prev = r->wprev = COV_NOPREV;
        qatomic_store_release(&r->init, true);
    }
    qemu_mutex_unlock(&cov_vcpus_lock);
}

/* From the generated code: the buffer is full, or the context is to be resolved again. */
static void cov_ring_slow(CovRing *r, uint64_t pc, uint64_t size)
{
    CovSlot *e;

    qemu_mutex_lock(&r->lock);
    if (unlikely(cov_dbg)) {
        cov_stats[r - cov_rings].slow++;
    }
    if (!qatomic_read(&r->resync) && r->space && !qatomic_read(&cov_procs_on) &&
        panda_current_asid(r->cpu) != r->ctx) {
        r->stale++;     /* an address space change that panda_cov_asid_changing did not see */
    }
    cov_ring_drain(r);
    while (qatomic_xchg(&r->resync, 0)) {
        cov_ring_resolve(r);
    }
    qatomic_set(&r->end, (uint64_t)(uintptr_t)r->lim);
    smp_mb();
    if (qatomic_read(&r->resync)) {
        qatomic_set(&r->end, (uint64_t)(uintptr_t)r->base);
    }
    e = (CovSlot *)(uintptr_t)r->cur;
    e->a = pc;
    e->b = size;
    qatomic_set(&r->cur, (uint64_t)(uintptr_t)(e + 1));
    if (r->direct) {
        /* now, while the process's mappings are the ones it ran with (one entry); if its record
         * ended since the resolve above (cov_proc_end on another thread: a reset, a write, an exec
         * on another vCPU), the block is the next record's */
        for (int i = 0; cov_ring_drain(r) && i < 3; i++) {
            cov_ring_resolve(r);
            e = r->base;
            e->a = pc;
            e->b = size;
            qatomic_set(&r->cur, (uint64_t)(uintptr_t)(e + 1));
        }
    }
    qemu_mutex_unlock(&r->lock);
}

/*
 * The edge slot of the edge prev -> pc in the context of @tag (@key = pc ^ tag). The slot holds
 * {pc ^ tag, prev} and a hit compares both words, so it means exactly this edge in exactly this
 * context (the tag is the context's, as for the block slots). The index is the top bits of the
 * Fibonacci hash of rotl(prev, 17) ^ key, as the generated code computes it (there as a byte
 * offset). Cheaper indexes without the multiply (bits of prev >> 1 ^ key, also with a per-TB
 * constant) conflicted on hot edges: 5 to 25 times the misses, which cost more than the multiply.
 */
static inline CovSlot *cov_eslot(CovRing *r, uint64_t prev, uint64_t key)
{
    return &r->eseen[((rol64(prev, 17) ^ key) * 0x9e3779b97f4a7c15ULL) >> (64 - COV_ESEEN_BITS)];
}

/* cov_ring_edge's recording: false if the context's process record ended meanwhile */
static bool cov_ring_edge_add(CovRing *r, uint64_t pc, uint64_t size, uint64_t prev)
{
    CovSpace *s = r->space;
    CovVcpu *v = r->v;

    RCU_READ_LOCK_GUARD();
    if (!cov_tab_has(qatomic_rcu_read(&s->blocks), pc, size)) {
        if (!cov_set_add(v, s, &s->blocks, pc, size)) {
            return false;
        }
        qatomic_set(&v->inserts, v->inserts + 1);
        if (unlikely(qatomic_read(&cov_procs_on))) {
            cov_proc_new_block(r->cpu, r->ctx, pc);
        }
    } else if (unlikely(cov_dbg)) {
        cov_stats[r - cov_rings].dups++;
    }
    if (prev != COV_NOPREV && !cov_tab_has(qatomic_rcu_read(&s->edges), prev, ~pc)) {
        if (!cov_set_add(v, s, &s->edges, prev, ~pc)) {
            return false;
        }
        qatomic_set(&v->inserts, v->inserts + 1);
    }
    return true;
}

/*
 * From the generated code with edges on: the block's edge slot missed (or a context change is
 * pending; a forced context has a fresh tag, so every slot misses). Records the block and the edge
 * as the callback path would (panda_cov_blocks_exec), then fills the slot for the context the block
 * was recorded in. A hit therefore implies the block too, so there is no separate block check.
 */
static void cov_ring_edge(CovRing *r, uint64_t pc, uint64_t size)
{
    uint64_t tag, prev;
    CovSlot *e;

    qemu_mutex_lock(&r->lock);
    if (unlikely(cov_dbg)) {
        CovStats *st = &cov_stats[r - cov_rings];
        st->slow++;
        st->misses++;
    }
    for (int i = 0;; i++) {
        while (qatomic_xchg(&r->resync, 0)) {
            cov_ring_resolve(r);
        }
        tag = qatomic_read(&r->tag);
        prev = r->prev;
        if (cov_blk.hi && (pc < cov_blk.lo || pc >= cov_blk.hi)) {
            goto out;   /* a shared (CF_PCREL) block run outside the range: every run misses */
        }
        if (!r->record || !r->space || cov_ring_edge_add(r, pc, size, prev) || i == 3) {
            break;
        }
        /* the record ended since the resolve (as in cov_ring_slow): the next record's */
        qatomic_set(&r->resync, 1);
    }
    /* in an unwanted context too, as the hit path does: its slots then hit (nothing recorded) */
    r->prev = pc;
    e = cov_eslot(r, prev, pc ^ tag);
    e->a = pc ^ tag;
    e->b = prev;
out:
    qemu_mutex_unlock(&r->lock);
}

static TCGHelperInfo cov_ring_edge_info = {
    .func = cov_ring_edge, .name = "cov_ring_edge", .flags = TCG_CALL_NO_RWG,
    .typemask = dh_typemask(void, 0) | dh_typemask(ptr, 1) | dh_typemask(i64, 2) |
                dh_typemask(i64, 3),
};

static TCGHelperInfo cov_ring_slow_info = {
    .func = cov_ring_slow, .name = "cov_ring_slow", .flags = TCG_CALL_NO_RWG,
    .typemask = dh_typemask(void, 0) | dh_typemask(ptr, 1) | dh_typemask(i64, 2) |
                dh_typemask(i64, 3),
};

/*
 * From the generated code with dedup on: the block's slot missed. Appends the block (or records it
 * at once, per-process tracking), then stores the slot's key for the context it went to.
 * @arg: size | slot << 32.
 */
static void cov_ring_miss(CovRing *r, uint64_t pc, uint64_t arg)
{
    uint64_t size = (uint32_t)arg, slot = arg >> 32;
    uint64_t cur = qatomic_read(&r->cur);

    if (!r->direct && cur < qatomic_read(&r->end)) {
        CovSlot *e = (CovSlot *)(uintptr_t)cur;
        e->a = pc;
        e->b = size;
        qatomic_set(&r->cur, cur + sizeof(CovSlot));
    } else {
        cov_ring_slow(r, pc, size);
    }
    /* a context forced meanwhile has a fresh tag, which this key will never match again */
    r->seen[slot] = pc ^ qatomic_read(&r->tag);
}

static TCGHelperInfo cov_ring_miss_info = {
    .func = cov_ring_miss, .name = "cov_ring_miss", .flags = TCG_CALL_NO_RWG,
    .typemask = dh_typemask(void, 0) | dh_typemask(ptr, 1) | dh_typemask(i64, 2) |
                dh_typemask(i64, 3),
};

/* The address of @slot in the seen array at @field of the ring: a constant with one vCPU (the
 * arrays are allocated at enable, before any block is translated with these ops). */
static void cov_gen_slot(TCGv_ptr dst, TCGv_ptr ring, bool one, size_t field, uint64_t slot)
{
    if (one) {
        uint64_t *a = *(uint64_t **)((char *)&cov_rings[0] + field);
        tcg_gen_movi_ptr(dst, (uintptr_t)(a + slot));
    } else {
        tcg_gen_ld_ptr(dst, ring, field);
        tcg_gen_addi_ptr(dst, dst, slot * sizeof(uint64_t));
    }
}

/* At translation (the bridge's tb_trans, for a block panda_cov_blocks_block accepted): the ops. */
void panda_cov_blocks_gen(void *opaque)
{
    const DisasContextBase *db = tcg_ctx->plugin_db;
    TranslationBlock *tb = db->tb;
    const TCGCPUOps *ops = current_cpu->cc->tcg_ops;
    uint64_t size = (uintptr_t)opaque;
    bool one = first_cpu && !CPU_NEXT(first_cpu);
    TCGv_ptr ring = tcg_temp_new_ptr();
    TCGv_i64 pc = tcg_temp_new_i64();
    TCGLabel *done = gen_new_label();

    if (one) {
        tcg_gen_movi_ptr(ring, (uintptr_t)&cov_rings[0]);
    } else {
        TCGv_i32 idx = tcg_temp_new_i32();
        tcg_gen_ld_i32(idx, tcg_env, offsetof(CPUState, cpu_index) - sizeof(CPUState));
        tcg_gen_andi_i32(idx, idx, PANDA_COV_MAX_CPUS - 1);
        tcg_gen_shli_i32(idx, idx, 8);      /* sizeof(CovRing) */
        tcg_gen_ext_i32_ptr(ring, idx);
        tcg_gen_addi_ptr(ring, ring, (uintptr_t)cov_rings);
    }
    if ((tb_cflags(tb) & CF_PCREL) && ops->gen_tb_pc) {
        ops->gen_tb_pc(pc, tb);
    } else {
        tcg_gen_movi_i64(pc, db->pc_first);
    }
    if (cov_dbg) {
        TCGv_i64 n = tcg_temp_new_i64();
        tcg_gen_ld_i64(n, ring, offsetof(CovRing, execs));
        tcg_gen_addi_i64(n, n, 1);
        tcg_gen_st_i64(n, ring, offsetof(CovRing, execs));
    }
    if (cov_blk.edges) {
        /*
         * hit: slot {pc ^ tag, prev} (cov_eslot) matches, so the edge into this block from prev,
         * and the block, are in the context's sets; then only prev = pc. The rest is the helper's.
         */
        TCGv_i64 key = tcg_temp_new_i64(), prev = tcg_temp_new_i64(), h = tcg_temp_new_i64();
        TCGv_i64 old = tcg_temp_new_i64();
        TCGv_ptr sp = tcg_temp_new_ptr(), base = tcg_temp_new_ptr();
        TCGLabel *miss = gen_new_label();

        tcg_gen_ld_i64(key, ring, offsetof(CovRing, tag));
        tcg_gen_xor_i64(key, key, pc);
        tcg_gen_ld_i64(prev, ring, offsetof(CovRing, prev));
        /* the slot's byte offset: cov_eslot's index << 4 */
        tcg_gen_rotli_i64(h, prev, 17);
        tcg_gen_xor_i64(h, h, key);
        tcg_gen_muli_i64(h, h, 0x9e3779b97f4a7c15ULL);
        tcg_gen_shri_i64(h, h, 64 - COV_ESEEN_BITS - 4);
        tcg_gen_andi_i64(h, h, (uint64_t)(COV_ESEEN_N - 1) << 4);
        tcg_gen_trunc_i64_ptr(sp, h);
        cov_gen_slot(base, ring, one, offsetof(CovRing, eseen), 0);
        tcg_gen_add_ptr(sp, sp, base);
        tcg_gen_ld_i64(old, sp, offsetof(CovSlot, a));
        tcg_gen_brcond_i64(TCG_COND_NE, old, key, miss);
        tcg_gen_ld_i64(old, sp, offsetof(CovSlot, b));
        tcg_gen_brcond_i64(TCG_COND_NE, old, prev, miss);
        tcg_gen_st_i64(pc, ring, offsetof(CovRing, prev));
        tcg_gen_br(done);
        gen_set_label(miss);
        tcg_gen_call3(cov_ring_edge_info.func, &cov_ring_edge_info, NULL, tcgv_ptr_temp(ring),
                      tcgv_i64_temp(pc), tcgv_i64_temp(tcg_constant_i64(size)));
    } else if (cov_dedup_on) {
        /* hit: the block is in the context's sets; the rest, rare, is the helper's */
        TCGv_i64 key = tcg_temp_new_i64(), old = tcg_temp_new_i64();
        TCGv_ptr sp = tcg_temp_new_ptr();
        uint64_t slot = qatomic_fetch_inc(&cov_tb_seq) & (COV_SEEN_N - 1);

        tcg_gen_ld_i64(key, ring, offsetof(CovRing, tag));
        tcg_gen_xor_i64(key, key, pc);
        cov_gen_slot(sp, ring, one, offsetof(CovRing, seen), slot);
        tcg_gen_ld_i64(old, sp, 0);
        tcg_gen_brcond_i64(TCG_COND_EQ, old, key, done);
        tcg_gen_call3(cov_ring_miss_info.func, &cov_ring_miss_info, NULL, tcgv_ptr_temp(ring),
                      tcgv_i64_temp(pc), tcgv_i64_temp(tcg_constant_i64(size | slot << 32)));
    } else {
        /* PANDA_COV_DEDUP=0: append every run */
        TCGv_ptr curp = tcg_temp_new_ptr();
        TCGv_i64 cur = tcg_temp_new_i64(), end = tcg_temp_new_i64();
        TCGLabel *fast = gen_new_label();
        tcg_gen_ld_i64(cur, ring, offsetof(CovRing, cur));
        tcg_gen_ld_i64(end, ring, offsetof(CovRing, end));
        tcg_gen_brcond_i64(TCG_COND_LTU, cur, end, fast);
        tcg_gen_call3(cov_ring_slow_info.func, &cov_ring_slow_info, NULL, tcgv_ptr_temp(ring),
                      tcgv_i64_temp(pc), tcgv_i64_temp(tcg_constant_i64(size)));
        tcg_gen_br(done);
        gen_set_label(fast);
        tcg_gen_trunc_i64_ptr(curp, cur);
        tcg_gen_st_i64(pc, curp, offsetof(CovSlot, a));
        tcg_gen_st_i64(tcg_constant_i64(size), curp, offsetof(CovSlot, b));
        tcg_gen_addi_i64(cur, cur, sizeof(CovSlot));
        tcg_gen_st_i64(cur, ring, offsetof(CovRing, cur));
    }
    gen_set_label(done);
}

bool panda_cov_blocks_inline(void)
{
    return cov_inline;
}

static void cov_ring_drain_locked(CovRing *r)
{
    qemu_mutex_lock(&r->lock);
    cov_ring_drain(r);
    qemu_mutex_unlock(&r->lock);
}

static void cov_ring_sync_work(CPUState *cpu, run_on_cpu_data d)
{
    cov_ring_drain_locked(d.host_ptr);
}

/*
 * Drain every vCPU's buffer, so the sets hold every block run so far: directly when the VM is
 * stopped or the buffer is the caller's own, otherwise on the vCPU's thread (run_on_cpu, waited
 * for). From another vCPU's thread while the VM runs, the other buffers are drained at their
 * vCPU's next exit, not waited for (waiting there could deadlock).
 */
static void cov_rings_sync(void)
{
    bool running = runstate_is_running();

    for (unsigned i = 0; i < PANDA_COV_MAX_CPUS; i++) {
        CovRing *r = &cov_rings[i];
        if (!qatomic_load_acquire(&r->init)) {
            continue;
        }
        if (!running || r->cpu == current_cpu) {
            cov_ring_drain_locked(r);
        } else if (current_cpu) {
            async_run_on_cpu(r->cpu, cov_ring_sync_work, RUN_ON_CPU_HOST_PTR(r));
        } else {
            bool held = bql_locked();
            if (!held) {
                bql_lock();
            }
            run_on_cpu(r->cpu, cov_ring_sync_work, RUN_ON_CPU_HOST_PTR(r));
            if (!held) {
                bql_unlock();
            }
        }
    }
}

/* The VM stopped (its vCPUs are paused): drain. It starts again, maybe in a loaded snapshot:
 * every vCPU resolves its context at its next block. */
static void cov_vm_state(void *opaque, bool running, RunState state)
{
    if (running) {
        cov_rings_force(NULL, COV_F_VM);
    } else {
        cov_rings_sync();
    }
}

/* What the vCPU ran so far is its current context's: drain, and resolve again at the next block. */
static void cov_ring_ctx_change(CPUState *cpu, int why)
{
    CovRing *r = &cov_rings[cpu->cpu_index % PANDA_COV_MAX_CPUS];

    if (!qatomic_load_acquire(&r->init)) {
        return;
    }
    qemu_mutex_lock(&r->lock);
    cov_ring_drain(r);
    cov_ring_force(r, why);
    qemu_mutex_unlock(&r->lock);
}

/* A guest write is about to change panda_current_asid (cb-support.c's panda_asid_reg_write). */
void panda_cov_asid_changing(CPUState *cpu)
{
    if (!qatomic_read(&cov_inline)) {
        return;
    }
    /* With processes tracked, the context is the process: it changes at a task switch or a
     * program start, not here. Unless an address space filter is on, or the process is not known
     * yet (then try again in the new address space). */
    if (qatomic_read(&cov_procs_on) && !qatomic_read(&cov_blk.filter) &&
        cov_vcpu(cpu->cpu_index % PANDA_COV_MAX_CPUS)->proc.pid >= 0) {
        return;
    }
    cov_ring_ctx_change(cpu, COV_F_ASID);
}

/* panda_fast_restore: drain the blocks run before the restore, resolve contexts again after. */
static void cov_rings_restored(void)
{
    if (qatomic_read(&cov_inline)) {
        cov_rings_sync();
        cov_rings_force(NULL, COV_F_OTHER);
    }
}

/* PANDA_COV_DEBUG: the counters, summed over vCPUs, since enable */
static void cov_stats_print(const char *where)
{
    CovStats t = {};
    uint64_t execs = 0;

    if (!cov_dbg) {
        return;
    }
    for (unsigned i = 0; i < PANDA_COV_MAX_CPUS; i++) {
        CovStats *st = &cov_stats[i];
        execs += cov_rings[i].execs;
        t.slow += st->slow;
        t.drains += st->drains;
        t.misses += st->misses;
        t.dups += st->dups;
        for (int k = 0; k < COV_F_N; k++) {
            t.force[k] += st->force[k];
        }
    }
    fprintf(stderr, "COVSTATS %s execs=%" PRIu64 " misses=%" PRIu64 " dups=%" PRIu64
            " slow=%" PRIu64 " drains=%" PRIu64 " f_asid=%" PRIu64 " f_task=%" PRIu64
            " f_prog=%" PRIu64 " f_vm=%" PRIu64 " f_owner=%" PRIu64 " f_other=%" PRIu64 "\n",
            where, execs, t.misses, t.dups, t.slow, t.drains, t.force[COV_F_ASID],
            t.force[COV_F_TASK], t.force[COV_F_PROG], t.force[COV_F_VM], t.force[COV_F_OWNER],
            t.force[COV_F_OTHER]);
}

static uint64_t cov_rings_stale(void)
{
    uint64_t n = 0;

    for (unsigned i = 0; i < PANDA_COV_MAX_CPUS; i++) {
        if (qatomic_load_acquire(&cov_rings[i].init)) {
            n += cov_rings[i].stale;
        }
    }
    return n;
}

/* At each run of an instrumented block (a QEMU plugin tb exec callback, no register sync: at a
 * block's start the CPU state in env is the architectural one). */
void panda_cov_blocks_exec(unsigned int cpu_index, void *udata)
{
    CovVcpu *v = cov_vcpu(cpu_index % PANDA_COV_MAX_CPUS);
    CPUState *cpu;
    uint64_t pc, asid, ctx, size = (uintptr_t)udata;
    CovSpace *s;
    int tries = 0;

    if (unlikely(!v->cpu)) {
        v->cpu = current_cpu;   /* a thread-local: read once, not at every block */
    }
    cpu = likely(cpu_index < PANDA_COV_MAX_CPUS) ? v->cpu : current_cpu;
    pc = cov_pc(cpu);
again:
    ctx = asid = panda_current_asid(cpu);

    if (unlikely(qatomic_read(&cov_procs_on))) {
        /* A task switch or program start shows at the first covered block after it: the
         * provider's current process is the one running it by then. */
        if (cov_proc_stale(v)) {
            cov_proc_enter(cpu, v);
        }
        if (!v->proc.want) {
            return;
        }
        ctx = v->proc.ctx;
    }
    if (cov_blk.filter && asid != cov_blk.asid) {
        return;
    }
    if (cov_blk.hi && (pc < cov_blk.lo || pc >= cov_blk.hi)) {
        return;     /* a shared (CF_PCREL) block, running at an address outside the range */
    }
    s = v->cur;
    if (unlikely(!s || s->id != ctx)) {
        s = v->cur = cov_space(v, ctx);
    }
    if (!cov_tab_has(qatomic_rcu_read(&s->blocks), pc, size)) {
        if (!cov_set_add(v, s, &s->blocks, pc, size)) {
            /* its record ended since the resolve (cov_proc_end, which made it stale) */
            if (++tries <= 3) {
                goto again;
            }
            return;
        }
        v->inserts++;
        if (unlikely(cov_procs_on)) {
            cov_proc_new_block(cpu, ctx, pc);
        }
    }
    if (cov_blk.edges) {
        if (v->prev_valid && v->prev_ctx == ctx &&
            !cov_tab_has(qatomic_rcu_read(&s->edges), v->prev_pc, ~pc) &&
            cov_set_add(v, s, &s->edges, v->prev_pc, ~pc)) {
            v->inserts++;
        }
        v->prev_pc = pc;
        v->prev_ctx = ctx;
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
    cov_rings_sync();
    cov_blk.lo = lo;
    cov_blk.hi = hi;
    cov_blk.edges = flags & PANDA_COV_BLOCKS_EDGES;
    /* the ops are plain TCG (any host), but handle the buffer cursor as a 64-bit host pointer */
    qatomic_set(&cov_inline, TCG_TARGET_REG_BITS == 64 &&
                             g_strcmp0(g_getenv("PANDA_COV_INLINE"), "0"));
    cov_dbg = g_getenv("PANDA_COV_DEBUG") != NULL;
    cov_dedup_on = g_strcmp0(g_getenv("PANDA_COV_DEDUP"), "0") || cov_ring_direct();
    if (cov_inline && !cov_vmstate_on) {
        qemu_add_vm_change_state_handler(cov_vm_state, NULL);
        cov_vmstate_on = true;
    }
    if (cov_inline) {
        CPUState *cpu;
        CPU_FOREACH(cpu) {
            CovRing *r = &cov_rings[cpu->cpu_index % PANDA_COV_MAX_CPUS];
            cov_ring_init(r, cpu);
            qemu_mutex_lock(&r->lock);
            if (cov_blk.edges && !r->eseen) {
                r->eseen = g_new0(CovSlot, COV_ESEEN_N);
            }
            r->prev = r->wprev = COV_NOPREV;    /* as the callback path's prev_valid */
            qemu_mutex_unlock(&r->lock);
        }
    }
    qatomic_set(&panda_cov_watch_asid, cov_inline);
    qatomic_set(&cov_blk.on, true);
    cov_rings_force(NULL, COV_F_OTHER);
    panda_bridge_tb_trans_sync();
    cov_flush();
    return 0;
}

void panda_cov_blocks_disable(void)
{
    if (cov_blk.on) {
        qatomic_set(&cov_blk.on, false);
        cov_rings_sync();
        cov_rings_force(NULL, COV_F_OTHER);  /* blocks still translated with the ops record nothing */
        if (cov_rings_stale() && g_getenv("PANDA_COV_DEBUG")) {
            warn_report("block coverage: %" PRIu64 " buffers ran in an address space they did "
                        "not see change to", cov_rings_stale());
        }
        panda_bridge_drop_instrumented(PANDA_INSTR_COVBLK);
    }
}

bool panda_cov_blocks_on(void)
{
    return cov_blk.on;
}

void panda_cov_blocks_filter_asid(bool on, uint64_t asid)
{
    cov_rings_sync();
    cov_blk.asid = asid;
    qatomic_set(&cov_blk.filter, on);
    cov_rings_force(NULL, COV_F_OTHER);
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
        e.asid = s->id;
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

static size_t cov_blocks_get(PandaCovBlock *out, size_t max, bool one_asid, uint64_t asid);

size_t panda_cov_blocks_get(PandaCovBlock *out, size_t max, bool one_asid, uint64_t asid)
{
    cov_rings_sync();
    if (g_getenv("PANDA_COV_DEBUG")) {
        fprintf(stderr, "COVDEBUG stale=%" PRIu64 " inline=%d dedup=%d direct=%d\n",
                cov_rings_stale(), cov_inline, cov_dedup_on, cov_ring_direct());
        cov_stats_print("blocks_get");
    }
    return cov_blocks_get(out, max, one_asid, asid);
}

static size_t cov_blocks_get(PandaCovBlock *out, size_t max, bool one_asid, uint64_t asid)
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

    cov_rings_sync();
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
    qatomic_set(&s->tag, cov_tag_new());
    cov_tab_free(b);
    cov_tab_free(e);
}

/* Forget the blocks and edges of @asid (one_asid) or of all. A block its vCPU is looking up at
 * this moment may be missed once. */
void panda_cov_blocks_clear(bool one_asid, uint64_t asid)
{
    cov_rings_sync();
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
    cov_rings_force(NULL, COV_F_OTHER);
}

bool panda_cov_blocks_active(void)
{
    return cov_blk.on;
}

/* ---------------------------------------------------------------------------------------------
 * Per-process coverage as drcov (panda_cov_procs_*): see panda_api.h.
 * One record per process program: the process key (pid, start time) until an exec. The block
 * list's context is the record (CovProc.id), not the address space: address space ids can be the
 * same for every process (ppc64's hash MMU), live on two CPUs at once (loongarch's per-CPU ASIDs)
 * or change under a running process (mips ASIDs at fork and rollover). Its images (one per file path: lowest base, highest
 * end, as drcov's module table has them) grow from the provider's snapshots, taken only when a new
 * block of the record lies outside all of them (and not on a page already found unmapped).
 * --------------------------------------------------------------------------------------------- */
typedef struct CovProc {
    uint64_t id;            /* the block list's context: COV_CTX_PROC | a counter */
    uint64_t asid, start;   /* asid: the address space id when the record was made (reported) */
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

#define cov_prov panda_proc_prov     /* panda_proc.c */
static bool cov_procs_lock_init;
static GHashTable *cov_live;            /* CovProc by (pid, start): not ended */
static uint64_t cov_proc_ids;
static GPtrArray *cov_done;             /* CovProc, ended, with blocks */
static int cov_filter = -1;             /* the process filter of the wanted names; -1: every process */
static bool cov_watching;               /* the provider watches on coverage's behalf */
static uint64_t cov_switches, cov_snapshots;

void panda_cov_task_switched(CPUState *cpu)
{
    if (qatomic_read(&cov_procs_on)) {
        if (cov_inline) {
            cov_ring_ctx_change(cpu, COV_F_TASK);
        }
        cov_vcpu(cpu->cpu_index % PANDA_COV_MAX_CPUS)->switch_epoch++;
    }
}

static guint cov_proc_hash(gconstpointer p)
{
    const CovProc *r = p;
    return cov_key_hash(0, r->start, (uint32_t)r->pid);
}

static gboolean cov_proc_equal(gconstpointer a, gconstpointer b)
{
    const CovProc *x = a, *y = b;
    return x->pid == y->pid && x->start == y->start;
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

/* The block list's entries of @r's context: move them into @r (or drop them if @r is not
 * wanted). Each vCPU's sets of that context are swapped out and marked ended under its lock, so a
 * block a vCPU adds meanwhile is either moved or refused (and added to the vCPU's next record).
 * Under cov_procs_lock. */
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
        s = cov_dir_find(v->dir, r->id);
        if (!s) {
            qemu_spin_unlock(&v->lock);
            continue;
        }
        t[0] = s->blocks;
        t[1] = s->edges;
        qatomic_rcu_set(&s->blocks, COV_EMPTY);
        qatomic_rcu_set(&s->edges, COV_EMPTY);
        qatomic_set(&s->tag, cov_tag_new());
        s->ended = true;
        qemu_spin_unlock(&v->lock);
        cov_rings_force(s, COV_F_OWNER);
        for (int k = 0; k < 2; k++) {
            if (r->wanted) {
                for (uint32_t j = 0; j < t[k]->cap; j++) {
                    uint64_t b = t[k]->e[j].b;
                    if (b) {
                        CovEntry e = { r->id, t[k]->e[j].a, k ? ~b : b };
                        g_array_append_val(all[k], e);
                    }
                }
            }
            cov_tab_free(t[k]);
        }
    }
}

/* @r ended (its program was replaced, or the records are being written or reset). Under the lock.
 * Every vCPU resolves its process again (cov_proc_stale) before it records another block, before
 * @r's sets are moved: a vCPU running @r's process (the forced rings of cov_proc_flush, a thread
 * on another vCPU when @r's program was replaced) then gets the process's next record, never @r. */
static void cov_proc_end(CovProc *r)
{
    qatomic_inc(&cov_procs_gen);
    smp_mb();
    cov_proc_flush(r);
    g_hash_table_remove(cov_byid, &r->id);
    g_hash_table_remove(cov_live, r);
    if (r->blocks->len) {
        g_ptr_array_add(cov_done, r);
    } else {
        cov_proc_free(r);
    }
}

/* Resolve the process @v runs (its key, its record, whether it is wanted). */
static void cov_proc_enter(CPUState *cpu, CovVcpu *v)
{
    CovVcpuProc *p = &v->proc;
    int32_t pid;
    uint64_t start;
    char name[64] = "?";
    CovProc *r, probe;
    uint64_t gen = qatomic_read(&cov_procs_gen), mask;
    int filter;
    bool wanted;

    p->epoch = v->switch_epoch;
    if (!cov_prov->current_key(cpu, &pid, &start)) {
        /* not known (yet): nothing is recorded until it is */
        p->gen = gen;
        p->pid = -1;
        p->ctx = COV_CTX_NONE;
        p->want = false;
        return;
    }
    if (gen == p->gen && pid == p->pid && start == p->start) {
        return;     /* switched back to the same process (another thread, or a kernel thread) */
    }
    p->gen = gen;
    p->pid = pid;
    p->start = start;
    if (cov_prov->current_name) {
        cov_prov->current_name(cpu, name, sizeof(name));
    }
    /* the process filter's verdict (panda_proc.c; it sees a rename in @name) */
    mask = panda_proc_filter_note(cpu, pid, start, name);
    filter = qatomic_read(&cov_filter);
    wanted = filter < 0 || (mask >> filter & 1);
    qemu_mutex_lock(&cov_procs_lock);
    cov_switches++;
    probe.pid = pid;
    probe.start = start;
    r = g_hash_table_lookup(cov_live, &probe);
    if (!r) {
        r = g_new0(CovProc, 1);
        r->id = COV_CTX_PROC | ++cov_proc_ids;
        r->asid = panda_current_asid(cpu);
        r->pid = pid;
        r->start = start;
        r->imgs = g_array_new(false, false, sizeof(CovImg));
        r->nomap = g_hash_table_new_full(g_int64_hash, g_int64_equal, g_free, NULL);
        r->blocks = g_array_new(false, false, sizeof(CovEntry));
        r->edges = g_array_new(false, false, sizeof(CovEntry));
        pstrcpy(r->name, sizeof(r->name), name);
        r->wanted = wanted;
        g_hash_table_add(cov_live, r);
        g_hash_table_insert(cov_byid, &r->id, r);
    }
    if (strcmp(r->name, name)) {
        pstrcpy(r->name, sizeof(r->name), name);     /* renamed (prctl) */
        r->wanted = r->wanted || wanted;
    }
    p->ctx = r->id;
    p->want = r->wanted;
    qemu_mutex_unlock(&cov_procs_lock);
}

void panda_cov_program_started(CPUState *cpu)
{
    uint64_t start;
    int32_t pid;
    CovProc *r, probe;

    if (!qatomic_read(&cov_procs_on)) {
        return;
    }
    if (cov_inline) {
        cov_ring_ctx_change(cpu, COV_F_PROG);   /* the blocks so far are the old program's */
    }
    cov_vcpu(cpu->cpu_index % PANDA_COV_MAX_CPUS)->proc.pid = -1;   /* resolve again */
    if (!cov_prov->current_key(cpu, &pid, &start)) {
        return;
    }
    /* the key survives the exec: the old program's record ends, the next block starts a new one */
    qemu_mutex_lock(&cov_procs_lock);
    probe.pid = pid;
    probe.start = start;
    r = g_hash_table_lookup(cov_live, &probe);
    if (r) {
        cov_proc_end(r);
    }
    qemu_mutex_unlock(&cov_procs_lock);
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

static void cov_proc_new_block(CPUState *cpu, uint64_t ctx, uint64_t pc)
{
    CovProc *r;
    uint64_t page = pc & ~(uint64_t)0xfff;

    qemu_mutex_lock(&cov_procs_lock);
    r = g_hash_table_lookup(cov_byid, &ctx);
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
    int filter = -1;

    if (!cov_prov || !cov_prov->watch) {
        return -1;
    }
    if (names) {
        PandaProcFilterSpec spec = { .kind = PANDA_PROC_FILTER_NAME, .name = names };
        filter = panda_proc_filter_add(&spec);
        if (filter < 0) {
            return -1;
        }
    }
    if (!cov_procs_lock_init) {
        qemu_mutex_init(&cov_procs_lock);
        cov_procs_lock_init = true;
    }
    qemu_mutex_lock(&cov_procs_lock);
    if (!cov_live) {
        cov_live = g_hash_table_new(cov_proc_hash, cov_proc_equal);
        cov_byid = g_hash_table_new(g_int64_hash, g_int64_equal);
        cov_done = g_ptr_array_new();
    }
    if (cov_filter >= 0) {
        panda_proc_filter_remove(cov_filter);
    }
    qatomic_set(&cov_filter, filter);
    qatomic_inc(&cov_procs_gen);
    qemu_mutex_unlock(&cov_procs_lock);
    qatomic_set(&cov_procs_inline, true);
    if (panda_cov_blocks_enable(lo, hi, flags)) {
        return -1;
    }
    qatomic_set(&cov_procs_on, true);
    if (!cov_watching) {
        cov_watching = true;
        panda_proc_watch(true);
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
    cov_rings_sync();
    qemu_mutex_lock(&cov_procs_lock);
    cov_procs_end_all();
    qatomic_inc(&cov_procs_gen);
    qemu_mutex_unlock(&cov_procs_lock);
    cov_rings_force(NULL, COV_F_OTHER);
}

void panda_cov_procs_stop(void)
{
    if (cov_watching) {
        cov_watching = false;
        panda_proc_watch(false);
    }
    if (cov_filter >= 0) {
        panda_proc_filter_remove(cov_filter);
        qatomic_set(&cov_filter, -1);
    }
    qatomic_set(&cov_procs_on, false);
    panda_cov_blocks_disable();
    qatomic_set(&cov_procs_inline, false);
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
    cov_rings_sync();
    cov_stats_print("procs_write");
    qemu_mutex_lock(&cov_procs_lock);
    cov_procs_end_all();
    stray = cov_blocks_get(NULL, 0, false, 0);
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
    cov_rings_force(NULL, COV_F_OTHER);
    if (fclose(s) || err) {
        return -1;
    }
    return n;
}
