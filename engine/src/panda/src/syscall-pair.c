/*
 * System calls paired in the engine (panda/syscall-pair.h): declared ABIs, task keys, the
 * general cases of entries and returns, and the translated-code parts
 * (panda/syscall-pair-tcg.h). The pending set's layout and its concurrency rules are in
 * syscall-pair-int.h; the functions translated code calls first are in syscall-pair-fast.c.
 *
 * Arming
 * ------
 * panda_sc_forms (declared forms) and panda_sc_ret_sites (some return wanted since the
 * declaration) are read at translation time; each change flushes translations. A run without a
 * declaration translates exactly as before, and its return sites stay as before while only
 * entries are wanted. Once translated, the return sites test P->armed (some return wanted now)
 * at run time: later arms and disarms flip it and drop the pending calls in exclusive work of
 * their own (sc_drop_ask), without a flush.
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */

#include "qemu/osdep.h"
#include "qemu/lockable.h"
#include "qemu/memalign.h"
#include "qemu/rcu.h"
#include "qemu/error-report.h"
#include "panda/plugin.h"
#include "system/tcg.h"
#include "hw/core/boards.h"
#include "tcg/tcg.h"
#include "tcg/tcg-op.h"
#include "exec/helper-head.h.inc"
#include "syscall-pair-int.h"
#include "task-locator-int.h"

uint32_t panda_sc_forms;
bool panda_sc_ret_sites;

#ifdef SC_TARGET

ScState *sc;
const uint64_t sc_zero_word;

/* --- Task keys ----------------------------------------------------------------------------- */

#ifdef SC_KEY_WORD
/*
 * The host address of guest RAM at @pa (the word, 4-byte aligned), or NULL. x86_64 kernels before
 * 5.9 keep the running task's stack top in the packed TSS (sp0 or sp1, at +4 or +12), so a 64-bit
 * word may be aligned to 4 bytes only.
 */
static const uint64_t *sc_map_word(uint64_t pa)
{
    hwaddr l = SC_WORD_BITS / 8, xlat;
    MemoryRegion *mr;

    if (pa & 3) {
        return NULL;
    }
    RCU_READ_LOCK_GUARD();
    mr = address_space_translate(&address_space_memory, pa, &xlat, &l, false,
                                 MEMTXATTRS_UNSPECIFIED);
    if (l < SC_WORD_BITS / 8 || !memory_region_is_ram(mr) || memory_region_is_ram_device(mr) ||
        !mr->ram_block) {
        return NULL;
    }
    return qemu_map_ram_ptr(mr->ram_block, xlat);
}

/* WORD, the cache missed: resolve for the base register's current value. The word, or NULL (the
 * call key is used meanwhile; the resolver runs again after SC_RETRY misses or a new base). */
static const uint64_t *sc_word_slow(ScState *P, CPUState *cpu, CPUArchState *env)
{
    ScVcpu *v = sc_vcpu(P, cpu);
    ScKey *k = &P->kc[cpu->cpu_index & (SC_VCPUS - 1)];
    uint64_t base = sc_word_base(env), pa;
    const uint64_t *w;

    if (base == v->fail_base && v->retry) {
        v->retry--;
        return NULL;
    }
    v->st.resolves++;
    pa = P->resolve ? P->resolve(P->rctx, cpu, base) : 0;
    w = pa ? sc_map_word(pa) : NULL;
    if (!w) {
        v->fail_base = base;
        v->retry = SC_RETRY;
        return NULL;
    }
    qatomic_set(&k->kword, w);
    qatomic_set(&k->kval, base);
    return w;
}
#endif

/*
 * The key at the boundary: PANDA_TASK_KEY_REG/WORD (*kb 0), CALL (*kb the user SP, never 0 at a
 * boundary), or NONE (nothing is kept: a WORD key whose word holds 0, or no user SP).
 */
static uint32_t sc_key(ScState *P, CPUState *cpu, CPUArchState *env, uint64_t *ka,
                       uint64_t *kb)
{
#ifdef SC_KEY_WORD
    if (P->key_form == PANDA_TASK_KEY_WORD) {
        ScKey *k = &P->kc[cpu->cpu_index & (SC_VCPUS - 1)];
        const uint64_t *w = k->kword;

        if (k->kval != sc_word_base(env)) {
            w = sc_word_slow(P, cpu, env);
        }
        if (w) {
            *ka = sc_word_read(w);
            *kb = 0;
            return *ka ? PANDA_TASK_KEY_WORD : PANDA_TASK_KEY_NONE;
        }
    }
#elif defined(SC_KEY_REG)
    if (P->key_form == PANDA_TASK_KEY_REG) {
        *ka = sc_task_reg(env);
        *kb = 0;
        return PANDA_TASK_KEY_REG;
    }
#endif
    *ka = sc_root(env);
    *kb = sc_user_sp(env);
    return *kb ? PANDA_TASK_KEY_CALL : PANDA_TASK_KEY_NONE;
}

uint32_t panda_task_key(CPUState *cpu, uint64_t *key)
{
    ScState *P = qatomic_read(&sc);
    uint64_t ka, kb;
    uint32_t t;

    if (!P || !sc_at_user(cpu_env(cpu))) {
        return PANDA_TASK_KEY_NONE;
    }
    t = sc_key(P, cpu, cpu_env(cpu), &ka, &kb);
    *key = t == PANDA_TASK_KEY_CALL ? ka ^ kb : ka;
    return t;
}

/* --- Child watches --------------------------------------------------------------------- */

void sc_watch_add(ScState *P, ScRec *r, CPUArchState *env)
{
    unsigned old = 0;

    QEMU_LOCK_GUARD(&P->lock);
    for (unsigned i = 0; i < SC_WATCH; i++) {
        if (!P->watch[i].r) {
            old = i;
            qatomic_inc(P->watch_n);
            break;
        }
        if (P->watch[i].seq < P->watch[old].seq) {
            old = i;
        }
    }
    /* full: the oldest watch goes (most likely a caller killed while it waited, whose call
     * stays pending until its key is used again) */
    P->watch[old] = (ScWatch) {
        .r = r, .id = r->c.id, .root = sc_root(env), .retpc = r->c.pc + r->c.len,
        .seq = ++P->watch_seq,
    };
}

static void sc_watch_del(ScState *P, ScRec *r, uint64_t id)
{
    QEMU_LOCK_GUARD(&P->lock);
    for (unsigned i = 0; i < SC_WATCH; i++) {
        if (P->watch[i].r == r && P->watch[i].id == id) {
            P->watch[i].r = NULL;
            qatomic_dec(P->watch_n);
            return;
        }
    }
}

/* --- Entries ------------------------------------------------------------------------------- */

uint64_t sc_arg_mem(ScAbi *A, CPUArchState *env, unsigned r, unsigned off)
{
    uint64_t v = 0;
    unsigned n = A->mask == UINT32_MAX ? 4 : 8;

    if (cpu_memory_rw_debug(env_cpu(env), (sc_reg(env, A->abi.form, r) + off) & A->mask, &v, n,
                            false) != 0) {
        return 0;
    }
    /* in the guest's byte order */
    if (sc_guest_be(env)) {
        return n == 4 ? be32_to_cpu((uint32_t)v) : be64_to_cpu(v);
    }
    return n == 4 ? le32_to_cpu((uint32_t)v) : le64_to_cpu(v);
}

/* A record another vCPU's entry delivery may still be writing: not to be evicted. The acquire
 * pairs with the release store of the vCPU's next pin: once the pin has moved on, that
 * delivery's writes are ordered before the evictor's. */
static bool sc_pinned(ScState *P, const ScRec *r, int self)
{
    unsigned n = current_machine ? current_machine->smp.max_cpus : SC_VCPUS;

    for (unsigned c = 0; c < n && c < SC_VCPUS; c++) {
        if (c != (unsigned)self && qatomic_load_acquire(&P->v[c].dlv) == r) {
            return true;
        }
    }
    return false;
}

/* The result of sc_claim: the way, and the depth bits to publish */
#define SC_CLAIM(way, low) ((int)(way) | ((int)(low) << 8))

/*
 * The key's records in set @s that its task, entering a new call with user stack pointer @usp,
 * can no longer return to are dropped (no return delivered):
 *   - every one, if the newest has not seen a return of the key since its entry: a task that
 *     enters again has returned to user mode, so the task that made it is gone (killed while it
 *     waited) and the key is reused. Not a shared_child call under the call key: its child
 *     runs under that key.
 *   - one a signal handler left (a return went elsewhere) that has the entry's stack pointer:
 *     a handler runs on a frame of its own, so the handler did not return to the call (a
 *     longjmp out of it) and the task is back at the call's frame.
 * Without this, such a call would take a later return of its key at its address.
 */
static void sc_prune(ScState *P, CPUState *cpu, unsigned s, uint64_t tb, uint64_t ka,
                     uint64_t kb, uint64_t usp)
{
    uint64_t *T = P->sets[s].tag;
    uint64_t tw[SC_WAYS];
    unsigned top = 0;
    int newest = -1;
    bool dead;

    for (unsigned w = 0; w < SC_WAYS; w++) {
        uint64_t t = qatomic_load_acquire(&T[w]);
        ScRec *r = sc_rec(P, s, w);

        tw[w] = 0;
        if (!t || (t & ~SC_TAG_LOW) != tb || r->ka != ka || r->kb != kb) {
            continue;
        }
        tw[w] = t;
        if (newest < 0 || ((t >> 1) & SC_DEPTH_MAX) > top) {
            newest = w;
            top = (t >> 1) & SC_DEPTH_MAX;
        }
    }
    if (newest < 0) {
        return;
    }
    dead = !(sc_rec(P, s, newest)->rflags & SC_R_HANDLER) &&
           !(kb && (sc_rec(P, s, newest)->rflags & SC_W_CHILD));
    for (unsigned w = 0; w < SC_WAYS; w++) {
        ScRec *r = sc_rec(P, s, w);
        uint64_t t = tw[w];

        if (!t || (t & SC_BUSY) || qatomic_cmpxchg(&T[w], t, t | SC_BUSY) != t) {
            continue;
        }
        if (r->ka != ka || r->kb != kb ||
            !(dead || ((r->rflags & SC_R_HANDLER) && r->usp == usp))) {
            qatomic_store_release(&T[w], t);
            continue;
        }
        if (r->rflags & SC_W_CHILD) {
            sc_watch_del(P, r, r->c.id);
        }
        sc_vcpu(P, cpu)->st.evicted++;
        qatomic_store_release(&T[w], 0);
        qatomic_dec(&P->sets[s].cnt);
    }
}

/*
 * The key's records renumbered 1, 2, ... in their order: its depth reached SC_DEPTH_MAX (records
 * left by calls that did not return, each evicted in turn, while the key kept making calls).
 */
static void sc_renumber(ScState *P, unsigned s, uint64_t tb, uint64_t ka, uint64_t kb)
{
    uint64_t *T = P->sets[s].tag;
    unsigned way[SC_WAYS], n = 0;
    uint64_t tw[SC_WAYS];

    for (unsigned w = 0; w < SC_WAYS; w++) {
        uint64_t t = qatomic_load_acquire(&T[w]);
        ScRec *r = sc_rec(P, s, w);
        unsigned i = n++;

        if (!t || (t & SC_BUSY) || (t & ~SC_TAG_LOW) != tb || r->ka != ka || r->kb != kb) {
            n--;
            continue;
        }
        while (i && ((tw[i - 1] >> 1) & SC_DEPTH_MAX) > ((t >> 1) & SC_DEPTH_MAX)) {
            tw[i] = tw[i - 1];
            way[i] = way[i - 1];
            i--;
        }
        tw[i] = t;
        way[i] = w;
    }
    for (unsigned i = 0; i < n; i++) {
        qatomic_cmpxchg(&T[way[i]], tw[i], tb | ((uint64_t)(i + 1) << 1));
    }
}

/*
 * A key's entry into a set whose way 0 was not free at once: a free way and the key's depth;
 * if the set is full, its oldest record without BUSY is evicted. SC_CLAIM(way, depth << 1),
 * claimed with BUSY and counted, or -1 (every way busy or pinned).
 */
static int sc_claim(ScState *P, CPUState *cpu, unsigned s, uint64_t tb, uint64_t ka,
                    uint64_t kb, uint64_t usp)
{
    uint64_t *T = P->sets[s].tag;
    ScVcpu *v = sc_vcpu(P, cpu);

    sc_prune(P, cpu, s, tb, ka, kb, usp);
    for (unsigned tries = 0; tries < 8; tries++) {
        unsigned depth = 0;
        int free_way = -1, victim = -1;
        uint64_t vt = 0, vage = UINT64_MAX, tag;

        for (unsigned w = 0; w < SC_WAYS; w++) {
            uint64_t t = qatomic_load_acquire(&T[w]);
            ScRec *r = sc_rec(P, s, w);

            if (!t) {
                if (free_way < 0) {
                    free_way = w;
                }
                continue;
            }
            if ((t & ~SC_TAG_LOW) == tb && r->ka == ka && r->kb == kb) {
                unsigned d = (t >> 1) & SC_DEPTH_MAX;
                depth = d > depth ? d : depth;
            }
            if (!(t & SC_BUSY) && (r->c.id >> 8) < vage &&
                !sc_pinned(P, r, cpu->cpu_index)) {
                vage = r->c.id >> 8;            /* the vCPUs' entry counts: an age */
                victim = w;
                vt = t;
            }
        }
        if (depth == SC_DEPTH_MAX) {
            sc_renumber(P, s, tb, ka, kb);
            continue;
        }
        depth++;
        tag = tb | (depth << 1);
        if (free_way >= 0) {
            if (qatomic_cmpxchg(&T[free_way], 0, tag | SC_BUSY) == 0) {
                qatomic_inc(&P->sets[s].cnt);
                return SC_CLAIM(free_way, depth << 1);
            }
        } else if (victim >= 0) {
            ScRec *r = sc_rec(P, s, victim);

            if (qatomic_cmpxchg(&T[victim], vt, vt | SC_BUSY) == vt) {
                /*
                 * The owner may have returned and entered again since the tag was read: the same
                 * key and depth give the same tag, so the CAS doesn't show it. The new call's
                 * pin was set before its tag, so it is seen here; then the record is given back.
                 */
                if (sc_pinned(P, r, cpu->cpu_index)) {
                    qatomic_store_release(&T[victim], vt);
                    continue;
                }
                v->st.evicted++;                /* taken over: the count is unchanged */
                if (r->rflags & SC_W_CHILD) {
                    sc_watch_del(P, r, r->c.id);
                }
                qatomic_set(&T[victim], tag | SC_BUSY);
                return SC_CLAIM(victim, depth << 1);
            }
        } else {
            break;
        }
    }
    v->st.not_kept++;
    return -1;
}

/* The set and way of a record */
static void sc_where(ScState *P, const ScRec *r, unsigned *s, unsigned *w)
{
    size_t off = ((const uint8_t *)r - P->recs) / P->stride;

    *s = off / SC_WAYS;
    *w = off % SC_WAYS;
}

/*
 * A call kept late from its entry callback while an arm this vCPU asked for is queued: the call
 * whose entry armed the returns (its entry count is the one the vCPU had when it asked). The
 * vCPU runs no guest code before the drop, so its return is seen: the drop keeps it.
 */
static void sc_arm_keep(ScState *P, CPUState *cpu, const PandaSyscallCall *c)
{
    unsigned k = cpu->cpu_index & (SC_VCPUS - 1);

    QEMU_LOCK_GUARD(&P->lock);
    if (P->arm_from[k] && (c->id >> 8) + 1 == P->arm_from[k]) {
        P->arm_keep[k] = c->id;
    }
}

/*
 * Keep the call in the vCPU's slot (not kept at the entry; the consumer asked for it): claim a
 * record, copy, publish. False if no record could be taken.
 */
static bool sc_keep_late(ScState *P, CPUState *cpu, CPUArchState *env, ScAbi *A,
                         PandaSyscallCall *slot)
{
    uint64_t ka, kb, hm, tb;
    uint32_t kt = sc_key(P, cpu, env, &ka, &kb);
    ScVcpu *v = sc_vcpu(P, cpu);
    unsigned s;
    int cl;
    ScRec *r;

    if (kt == PANDA_TASK_KEY_NONE) {
        return false;
    }
    hm = sc_mix(ka, kb);
    s = sc_set(P, hm);
    tb = sc_tag(hm);
    cl = sc_claim(P, cpu, s, tb, ka, kb, sc_user_sp(env));
    if (cl < 0) {
        return false;
    }
    r = sc_rec(P, s, cl & 0xff);
    r->ka = ka;
    r->kb = kb;
    r->rflags = sc_bit(A->abi.shared_child, sc_index(&A->abi, slot->nr)) ? SC_W_CHILD : 0;
    r->usp = sc_user_sp(env);
    r->root = sc_root(env);
    memcpy(&r->c, slot, P->slot_stride);
    r->c.key = kt == PANDA_TASK_KEY_CALL ? ka ^ kb : ka;
    r->c.keytype = kt;
    SC_COUNT(v, kept);
    if (P->key_form == PANDA_TASK_KEY_WORD && kt == PANDA_TASK_KEY_CALL) {
        v->st.call_key++;
    }
    if (r->rflags & SC_W_CHILD) {
        sc_watch_add(P, r, env);
    }
    qatomic_store_release(&P->sets[s].tag[cl & 0xff], tb | (cl >> 8));
    if (unlikely(qatomic_read(&P->arm_from[cpu->cpu_index & (SC_VCPUS - 1)]))) {
        sc_arm_keep(P, cpu, &r->c);
    }
    return true;
}

static bool sc_take(ScState *P, unsigned s, unsigned w, uint64_t t);

/* Pop a published record of this vCPU's task (the entry's consumer said NOKEEP). Another vCPU
 * may hold BUSY for a moment (a child's copy, or an evictor that finds the record pinned). */
static void sc_unkeep(ScState *P, ScRec *r)
{
    unsigned s, w;
    uint64_t t;

    sc_where(P, r, &s, &w);
    t = qatomic_read(&P->sets[s].tag[w]) & ~SC_BUSY;
    if (r->rflags & SC_W_CHILD) {
        sc_watch_del(P, r, r->c.id);
    }
    if (t && sc_take(P, s, w, t)) {
        qatomic_store_release(&P->sets[s].tag[w], 0);
        qatomic_dec(&P->sets[s].cnt);
    }
}

void panda_syscall_keep(CPUState *cpu, PandaSyscallCall *c, bool keep)
{
    ScState *P = qatomic_read(&sc);
    ScVcpu *v;

    if (!P || keep == (c->keytype != PANDA_TASK_KEY_NONE)) {
        return;
    }
    v = sc_vcpu(P, cpu);
    if (!keep) {
        ScRec *r = container_of(c, ScRec, c);

        if (v->dlv == r) {              /* the record this vCPU's entry is delivering */
            sc_unkeep(P, r);
            qatomic_store_release(&v->dlv, NULL);
        }
    } else if (c == v->slot) {
        ScAbi *A = P->by_id[c->abi];

        if (A && !sc_bit(A->abi.noreturn, sc_index(&A->abi, c->nr))) {
            sc_keep_late(P, cpu, cpu_env(cpu), A, c);    /* never a noreturn call */
        }
    }
}

/*
 * An entry whose number is wanted (w != 0), any case: kept in its task's set if its return is
 * wanted, delivered if its entry is.
 */
static void sc_enter(ScState *P, ScAbi *A, CPUState *cpu, CPUArchState *env, unsigned w,
                     int64_t nr, uint64_t pc, uint32_t len)
{
    int ci = cpu->cpu_index;
    ScVcpu *v = &P->v[ci & (SC_VCPUS - 1)];
    PandaSyscallCall *c;

    if (w & SC_W_RET) {
        uint64_t ka, kb, hm, tb, tag;
        uint32_t kt = sc_key(P, cpu, env, &ka, &kb);
        unsigned s;
        int cl;
        ScRec *r;

        if (unlikely(kt == PANDA_TASK_KEY_NONE)) {
            goto not_kept;
        }
        hm = sc_mix(ka, kb);
        s = sc_set(P, hm);
        tb = sc_tag(hm);
        cl = sc_claim(P, cpu, s, tb, ka, kb, sc_user_sp(env));
        if (cl < 0) {
            goto not_kept;
        }
        tag = tb | (cl >> 8);
        r = sc_rec(P, s, cl & 0xff);
        r->ka = ka;
        r->kb = kb;
        r->rflags = w & SC_W_CHILD;
        r->usp = sc_user_sp(env);
        r->root = sc_root(env);
        c = &r->c;
        sc_fill(false, A, v, ci, env, c, nr, pc, len);
        c->key = kt == PANDA_TASK_KEY_CALL ? ka ^ kb : ka;
        c->keytype = kt;
        SC_COUNT(v, kept);
        if (P->key_form == PANDA_TASK_KEY_WORD && kt == PANDA_TASK_KEY_CALL) {
            v->st.call_key++;
        }
        if (r->rflags & SC_W_CHILD) {
            sc_watch_add(P, r, env);
        }
        qatomic_store_release(&v->dlv, r);
        qatomic_store_release(&P->sets[s].tag[cl & 0xff], tag);
        if (w & SC_W_ENTRY) {
            sc_deliver_entry(P->by_id[c->abi], cpu, c);
        }
        return;
    }
not_kept:
    c = v->slot;
    sc_fill(false, A, v, ci, env, c, nr, pc, len);
    if (w & SC_W_ENTRY) {
        sc_deliver_entry(P->by_id[c->abi], cpu, c);
    }
}

void sc_enter_full(CPUArchState *env, uint32_t wl, int64_t nr, uint64_t pc)
{
    ScState *P = sc;

    sc_enter(P, P->abi[wl >> 16], env_cpu(env), env, wl & 0xff, nr, pc, (wl >> 8) & 0xff);
}

void panda_sc_enter_c(CPUState *cpu, unsigned form, uint64_t pc, uint32_t len)
{
    ScState *P = qatomic_read(&sc);
    CPUArchState *env = cpu_env(cpu);
    ScAbi *A;
    unsigned w;
    int64_t nr;

    if (!P || form >= PANDA_SYSCALL_FORM_COUNT || !(A = P->abi[form])) {
        return;
    }
    nr = sc_nr(A, env);
    w = qatomic_read(&A->want[sc_index(&A->abi, nr)]);
    if (w) {
        /* the fast functions (the general layout), as from translated code */
        w |= len << 8 | form << 16;
        if (P->key_form != PANDA_TASK_KEY_CALL) {
            sc_enter_c_task(env, w, nr, pc);
        } else {
            sc_enter_c_call(env, w, nr, pc);
        }
    }
}

/* The entry being delivered on @cpu (inject.c's panda_inject_hold): its SC_ENTRY_* state, and
 * the call (NULL: none) */
uint32_t *panda_sc_entry_st_of(CPUState *cpu)
{
    ScState *P = qatomic_read(&sc);

    return P && cpu ? &sc_vcpu(P, cpu)->entry_st : NULL;
}

PandaSyscallCall *panda_sc_entry_call_of(CPUState *cpu)
{
    ScState *P = qatomic_read(&sc);

    return P && cpu ? sc_vcpu(P, cpu)->entry_call : NULL;
}

/* After a delivery whose callback held the call: it is not made now, so it has no return */
void panda_sc_hold_end(CPUState *cpu)
{
    ScVcpu *v = sc_vcpu(sc, cpu);
    PandaSyscallCall *c = v->entry_call;

    v->entry_call = NULL;
    if (c && c->keytype != PANDA_TASK_KEY_NONE) {
        panda_syscall_keep(cpu, c, false);
    }
}

/* --- Returns ------------------------------------------------------------------------------- */

/* The key's newest record in set @s, or -1 */
static int sc_find(ScState *P, unsigned s, uint64_t tb, uint64_t ka, uint64_t kb)
{
    uint64_t *T = P->sets[s].tag;
    unsigned bd = 0;
    int best = -1;

    for (unsigned w = 0; w < SC_WAYS; w++) {
        uint64_t t = qatomic_read(&T[w]);
        ScRec *r = sc_rec(P, s, w);

        if ((t & ~SC_TAG_LOW) != tb || r->ka != ka || r->kb != kb) {
            continue;
        }
        if (best < 0 || ((t >> 1) & SC_DEPTH_MAX) > bd) {
            best = w;
            bd = (t >> 1) & SC_DEPTH_MAX;
        }
    }
    return best;
}

/* Claim record @w of set @s (tag @t without BUSY) for its owner: a child's copy or an evictor
 * may hold BUSY for a moment. False if it is gone (evicted). */
static bool sc_take(ScState *P, unsigned s, unsigned w, uint64_t t)
{
    uint64_t *T = &P->sets[s].tag[w];

    for (unsigned spin = 0; spin < 100000; spin++) {
        uint64_t cur = qatomic_cmpxchg(T, t, t | SC_BUSY);

        if (cur == t) {
            return true;
        }
        if (cur != (t | SC_BUSY)) {
            return false;
        }
        cpu_relax();
    }
    return false;
}

static PandaSyscallCall *sc_child_slot(ScState *P, CPUState *cpu)
{
    return (PandaSyscallCall *)(P->cslots +
                                (size_t)(cpu->cpu_index & (SC_VCPUS - 1)) * P->slot_stride);
}

/*
 * A child's first return (a 0 at a watched call's return address, in its address space): the
 * caller's call, copied under BUSY into this vCPU's child slot, delivered CHILD. True if
 * delivered, or delivered before for this child. Once per child (key @ka, @kb): a child that comes back to user mode at that address
 * again before it moves on (an interrupt or a fault there) is not a new child.
 */
static bool sc_child(ScState *P, CPUState *cpu, CPUArchState *env, uint64_t pc, uint64_t ka,
                     uint64_t kb)
{
    uint64_t root = sc_root(env);
    PandaSyscallCall *c = sc_child_slot(P, cpu);

    for (unsigned i = 0; i < SC_WATCH; i++) {
        ScWatch wt;
        ScRec *r;
        ScAbi *A;
        unsigned s, w;
        uint64_t t;

        qemu_mutex_lock(&P->lock);
        wt = P->watch[i];
        qemu_mutex_unlock(&P->lock);
        r = wt.r;
        if (!r || wt.retpc != pc || wt.root != root) {
            continue;
        }
        if (wt.cka == ka && wt.ckb == kb) {
            return true;                        /* this child's, delivered */
        }
        A = P->by_id[r->c.abi];
        if (!A || sc_retval(A, env) != 0) {
            return false;
        }
        sc_where(P, r, &s, &w);
        t = qatomic_load_acquire(&P->sets[s].tag[w]);
        if (!t || (t & SC_BUSY) || r->c.id != wt.id ||
            qatomic_cmpxchg(&P->sets[s].tag[w], t, t | SC_BUSY) != t) {
            return false;
        }
        if (r->c.id != wt.id) {
            qatomic_store_release(&P->sets[s].tag[w], t);
            return false;
        }
        memcpy(c, &r->c, P->slot_stride);
        qatomic_store_release(&P->sets[s].tag[w], t);
        qemu_mutex_lock(&P->lock);
        if (P->watch[i].r == r && P->watch[i].id == wt.id) {
            P->watch[i].cka = ka;
            P->watch[i].ckb = kb;
        }
        qemu_mutex_unlock(&P->lock);
        sc_vcpu(P, cpu)->st.children++;
        sc_deliver(P->by_id[c->abi], cpu, c, 0, sc_ret_flags(A, cpu, c, 0) | PANDA_SYSCALL_CHILD);
        return true;
    }
    return false;
}

void sc_return_other(CPUArchState *env, unsigned s, unsigned w, uint64_t bt, ScRec *r)
{
    ScState *P = sc;
    CPUState *cpu = env_cpu(env);
    ScVcpu *v = sc_vcpu(P, cpu);
    uint64_t *T = &P->sets[s].tag[w];
    uint64_t pc = sc_dest_pc(env);
    ScAbi *A = P->by_id[r->c.abi];
    uint64_t i = sc_index(&A->abi, r->c.nr);
    int64_t ret = sc_retval(A, env);
    uint32_t flags = sc_ret_flags(A, cpu, &r->c, ret);
    uint64_t restart = r->c.pc + (A->abi.ret_skip ? r->c.len - A->abi.ret_skip : 0);

    if ((r->rflags & SC_R_HANDLER) && (pc == r->c.pc + r->c.len || pc == restart) &&
        sc_user_sp(env) != r->usp) {
        /* a signal handler at the call's own address (a shared system call instruction): a
         * return to the call's address after its handler ran has its stack pointer back */
        qatomic_store_release(T, bt);
        v->st.elsewhere++;
        return;
    }
    if (pc == r->c.pc + r->c.len) {
        if (ret == 0 && (r->rflags & SC_W_CHILD)) {
            /* the child, under the caller's key (a call key on its stack), once */
            PandaSyscallCall *c = sc_child_slot(P, cpu);

            if (r->rflags & SC_R_CHILD) {
                qatomic_store_release(T, bt);
                return;
            }
            r->rflags |= SC_R_CHILD;
            memcpy(c, &r->c, P->slot_stride);
            qatomic_store_release(T, bt);
            v->st.children++;
            sc_deliver(P->by_id[c->abi], cpu, c, 0, flags | PANDA_SYSCALL_CHILD);
            return;
        }
    } else if (pc == restart) {
        flags |= PANDA_SYSCALL_RESTART;
        v->st.restarts++;
    } else if (sc_bit(A->abi.ctx_replace, i) && sc_root(env) != r->root) {
        /* it succeeded (execve: in a new address space): no return. One that failed and
         * returns into a signal handler stays in its own, and is pending as below. */
        v->st.ended++;
        if (r->rflags & SC_W_CHILD) {
            sc_watch_del(P, r, r->c.id);
        }
        sc_deliver(P->by_id[r->c.abi], cpu, &r->c, 0, PANDA_SYSCALL_RETURN | PANDA_SYSCALL_ENDED);
        qatomic_store_release(T, 0);
        qatomic_dec(&P->sets[s].cnt);
        return;
    } else {
        if (qatomic_read(P->watch_n)) {
            /* a child's first return under a key whose calls a killed task left (they are
             * dropped at its first entry) */
            qatomic_store_release(T, bt);
            if (sc_child(P, cpu, env, pc, r->ka, r->kb) ||
                qatomic_cmpxchg(T, bt, bt | SC_BUSY) != bt) {
                return;
            }
        }
        r->rflags |= SC_R_HANDLER;              /* elsewhere: a signal handler; still pending */
        qatomic_store_release(T, bt);
        v->st.elsewhere++;
        return;
    }
    SC_COUNT(v, paired);
    if (r->rflags & SC_W_CHILD) {
        sc_watch_del(P, r, r->c.id);
    }
    sc_deliver(P->by_id[r->c.abi], cpu, &r->c, ret, flags);
    qatomic_store_release(T, 0);                /* the dispatch is final: popped */
    qatomic_dec(&P->sets[s].cnt);
}

void sc_return_full(CPUArchState *env, uint64_t ka, uint64_t kb)
{
    ScState *P = sc;
    CPUState *cpu = env_cpu(env);
    uint64_t hm = sc_mix(ka, kb), tb = sc_tag(hm), bt;
    unsigned s = sc_set(P, hm);
    uint64_t *T = P->sets[s].tag;
    ScVcpu *v = sc_vcpu(P, cpu);
    ScRec *r;
    int best;

    if (!qatomic_read(&P->sets[s].cnt)) {
        goto child;
    }
    best = sc_find(P, s, tb, ka, kb);
    if (best < 0) {
        v->st.misses++;
        goto child;
    }
    bt = qatomic_read(&T[best]) & ~SC_BUSY;
    r = sc_rec(P, s, best);
    if (!sc_take(P, s, best, bt)) {
        v->st.misses++;
        goto child;
    }
    if (r->ka != ka || r->kb != kb) {
        qatomic_store_release(&T[best], bt);    /* another key's record with the same tag */
        v->st.misses++;
        goto child;
    }
    sc_return_other(env, s, best, bt, r);
    return;
child:
    if (qatomic_read(P->watch_n)) {
        sc_child(P, cpu, env, sc_dest_pc(env), ka, kb);
    }
}

/* From translated code: the key could not be read inline (WORD: the cache missed), or a
 * return to AArch32 EL0 */
static void sc_ret_slow_helper(CPUArchState *env)
{
    ScState *P = sc;
    CPUState *cpu = env_cpu(env);
    uint64_t ka, kb;

    if (!sc_at_user(env) || !sc_key(P, cpu, env, &ka, &kb)) {
        return;
    }
    if (qatomic_read(&P->sets[sc_set(P, sc_mix(ka, kb))].cnt) || qatomic_read(P->watch_n)) {
        sc_return_full(env, ka, kb);
    }
}

/* --- Translated code ----------------------------------------------------------------------- */

/* Named panda_sc_* in -d op (tests/syscall_pair_tcg.py looks for them) */
#define SC_ENTER_INFO(fn, nm) {                                                                \
    .func = fn, .name = nm,                                                                    \
    .flags = 0,         /* the callback may write registers */                                 \
    .typemask = dh_typemask(void, 0) | dh_typemask(ptr, 1) | dh_typemask(i32, 2) |            \
                dh_typemask(i64, 3),                                                           \
}
/* [task key declared][the ABI's standard layout] */
static TCGHelperInfo sc_enter_info[2][2] = {
    { SC_ENTER_INFO(sc_enter_h_call, "panda_sc_enter_call"),
      SC_ENTER_INFO(sc_enter_h_call_s, "panda_sc_enter_call_s") },
    { SC_ENTER_INFO(sc_enter_h_task, "panda_sc_enter_task"),
      SC_ENTER_INFO(sc_enter_h_task_s, "panda_sc_enter_task_s") },
};
static TCGHelperInfo sc_ret_task_info = {
    .func = sc_ret_h_task, .name = "panda_sc_return_task",
    .flags = 0,
    .typemask = dh_typemask(void, 0) | dh_typemask(ptr, 1) | dh_typemask(i64, 2),
};
static TCGHelperInfo sc_ret_call_info = {
    .func = sc_ret_h_call, .name = "panda_sc_return_call",
    .flags = 0,
    .typemask = dh_typemask(void, 0) | dh_typemask(ptr, 1) | dh_typemask(i64, 2) |
                dh_typemask(i64, 3),
};
static TCGHelperInfo sc_ret_slow_info = {
    .func = sc_ret_slow_helper, .name = "panda_sc_return_slow",
    .flags = 0,
    .typemask = dh_typemask(void, 0) | dh_typemask(ptr, 1),
};

/* @p + @off as a pointer for a load: one displacement if it fits the host's */
static TCGv_ptr sc_gen_addr(TCGv_ptr p, intptr_t *off)
{
    if (*off != (int32_t)*off) {
        tcg_gen_addi_ptr(p, p, *off);
        *off = 0;
    }
    return p;
}

void panda_sc_gen_enter(unsigned form, uint32_t len, TCGv nr_tl)
{
    ScState *P = sc;
    ScAbi *A = P->abi[form];
    TCGLabel *skip = gen_new_label();
    TCGv_i64 i = tcg_temp_new_i64(), nr, n;
    TCGv_i32 w = tcg_temp_new_i32();
    TCGv_ptr p = tcg_temp_new_ptr();
    intptr_t off = (intptr_t)A->want;
    TCGHelperInfo *info = &sc_enter_info[P->key_form != PANDA_TASK_KEY_CALL][A->std];

#if TARGET_LONG_BITS == 64
    nr = nr_tl;
#else
    nr = tcg_temp_new_i64();
    tcg_gen_ext_i32_i64(nr, nr_tl);
#endif
    n = nr;
    /* the number as the ABI takes it, and its want byte: want[min(nr, nbits)] (unsigned: a
     * negative number is nbits) */
    if (A->abi.nr_width == 32 && TARGET_LONG_BITS == 64) {
        n = tcg_temp_new_i64();
        tcg_gen_ext32s_i64(n, nr);
    }
    tcg_gen_umin_i64(i, n, tcg_constant_i64(A->abi.nbits));
    tcg_gen_trunc_i64_ptr(p, i);
    tcg_gen_ld8u_i32(w, sc_gen_addr(p, &off), off);
    tcg_gen_brcondi_i32(TCG_COND_EQ, w, 0, skip);
    tcg_gen_ori_i32(w, w, len << 8 | form << 16);
    tcg_gen_call3(info->func, info, NULL, tcgv_ptr_temp(tcg_env), tcgv_i32_temp(w),
                  tcgv_i64_temp(n));
    gen_set_label(skip);
}

#ifdef SC_KEY_WORD
/*
 * WORD: the vCPU's ScKey, valid while the base register holds the value it was resolved for (a
 * word that cannot be resolved leaves it invalid: the C function, the call key). @ka the key,
 * @h its hash's product; to @slow if the cache is not valid.
 */
static void sc_gen_word(TCGv_i64 ka, TCGv_i64 h, TCGLabel *slow)
{
    ScState *P = sc;
    TCGv_ptr v = tcg_temp_new_ptr();
    TCGv_i64 g = tcg_temp_new_i64();
    intptr_t kv = (intptr_t)P->kc + offsetof(ScKey, kval), kw;

    tcg_gen_ld32u_i64(h, tcg_env, (int)(offsetof(ArchCPU, parent_obj.cpu_index) -
                                       offsetof(ArchCPU, env)));
    tcg_gen_shli_i64(h, h, 4);
    tcg_gen_trunc_i64_ptr(v, h);
    tcg_gen_ld_i64(h, sc_gen_addr(v, &kv), kv);
    kw = kv + offsetof(ScKey, kword) - offsetof(ScKey, kval);
#if SC_WORD_BASE_BITS == 64
    tcg_gen_ld_i64(g, tcg_env, SC_WORD_BASE_OFF);
#else
    tcg_gen_ld32u_i64(g, tcg_env, SC_WORD_BASE_OFF);
#endif
    tcg_gen_brcond_i64(TCG_COND_NE, h, g, slow);
    tcg_gen_ld_ptr(v, v, kw);
#if SC_WORD_BITS == 64
    tcg_gen_ld_i64(ka, v, 0);
#else
    tcg_gen_ld32u_i64(ka, v, 0);
#endif
    tcg_gen_muli_i64(h, ka, SC_HASH_K);
}
#endif

#if !defined(TARGET_I386) && !defined(TARGET_AARCH64)
/* A target_ulong field of env, zero-extended */
static inline void sc_gen_ld_tl(TCGv_i64 v, intptr_t off)
{
#if TARGET_LONG_BITS == 64
    tcg_gen_ld_i64(v, tcg_env, off);
#else
    tcg_gen_ld32u_i64(v, tcg_env, off);
#endif
}

/* The call key, as sc_root() and sc_user_sp() */
static void sc_gen_call_key(TCGv_i64 ka, TCGv_i64 kb)
{
#if defined(TARGET_ARM)
    tcg_gen_ld_i64(ka, tcg_env, offsetof(CPUARMState, cp15.ttbr0_el[1]));
    tcg_gen_andi_i64(ka, ka, 0x000000ffffffff80ull);
    tcg_gen_ld32u_i64(kb, tcg_env, offsetof(CPUARMState, regs[13]));
#elif defined(TARGET_RISCV)
    sc_gen_ld_tl(ka, offsetof(CPURISCVState, satp));
#if defined(TARGET_RISCV32)
    tcg_gen_andi_i64(ka, ka, SATP32_PPN);
#else
    tcg_gen_andi_i64(ka, ka, SATP64_PPN);
#endif
    sc_gen_ld_tl(kb, offsetof(CPURISCVState, gpr[2]));
#elif defined(TARGET_MIPS)
    sc_gen_ld_tl(ka, offsetof(CPUMIPSState, CP0_EntryHi));
    sc_gen_ld_tl(kb, offsetof(CPUMIPSState, CP0_EntryHi_ASID_mask));
    tcg_gen_and_i64(ka, ka, kb);
    sc_gen_ld_tl(kb, offsetof(CPUMIPSState, active_tc.gpr[29]));
#elif defined(TARGET_PPC)
    sc_gen_ld_tl(ka, offsetof(CPUPPCState, spr[SPR_BOOKE_PID]));
    sc_gen_ld_tl(kb, offsetof(CPUPPCState, gpr[1]));
#elif defined(TARGET_LOONGARCH64)
    tcg_gen_ld_i64(ka, tcg_env, offsetof(CPULoongArchState, sys_states[0].CSR_PGDL));
    tcg_gen_andi_i64(ka, ka, ~0xfffull);
    tcg_gen_ld_i64(kb, tcg_env, offsetof(CPULoongArchState, gpr[3]));
#endif
}

/* To @done unless the return is to user mode */
static void sc_gen_not_user(TCGLabel *done)
{
    TCGv_i32 m = tcg_temp_new_i32();

#if defined(TARGET_ARM)
    tcg_gen_ld_i32(m, tcg_env, offsetof(CPUARMState, uncached_cpsr));
    tcg_gen_andi_i32(m, m, CPSR_M);
    tcg_gen_brcondi_i32(TCG_COND_NE, m, ARM_CPU_MODE_USR, done);
#elif defined(TARGET_RISCV)
    /* U-mode (a guest of the hypervisor extension goes on to the C function, which tests it) */
    tcg_gen_ld8u_i32(m, tcg_env, offsetof(CPURISCVState, priv));
    tcg_gen_brcondi_i32(TCG_COND_NE, m, PRV_U, done);
#elif defined(TARGET_MIPS)
    tcg_gen_ld_i32(m, tcg_env, offsetof(CPUMIPSState, hflags));
    tcg_gen_andi_i32(m, m, MIPS_HFLAG_KSU);
    tcg_gen_brcondi_i32(TCG_COND_NE, m, MIPS_HFLAG_UM, done);
#elif defined(TARGET_PPC)
    tcg_gen_ld_i32(m, tcg_env, offsetof(CPUPPCState, msr));     /* the low word: MSR[PR] */
    tcg_gen_brcondi_i32(TCG_COND_TSTEQ, m, 1u << MSR_PR, done);
#elif defined(TARGET_LOONGARCH64)
    tcg_gen_ld_i32(m, tcg_env, offsetof(CPULoongArchState, sys_states[0].CSR_CRMD));  /* PLV */
    tcg_gen_andi_i32(m, m, R_CSR_CRMD_PLV_MASK);
    tcg_gen_brcondi_i32(TCG_COND_NE, m, 3, done);
#endif
}
#endif

void panda_sc_gen_return(void)
{
    ScState *P = sc;
    TCGLabel *done = gen_new_label(), *slow = NULL;
    TCGv_i64 ka = tcg_temp_new_i64(), kb = NULL, h = tcg_temp_new_i64();
    TCGv_i32 c = tcg_temp_new_i32();
    TCGv_ptr p = tcg_temp_new_ptr();
    intptr_t off = (intptr_t)P->sets + offsetof(ScSet, cnt);

    /* no return wanted now: nothing more */
    tcg_gen_ld8u_i32(c, tcg_constant_ptr(P->armed), 0);
    tcg_gen_brcondi_i32(TCG_COND_EQ, c, 0, done);

#if defined(TARGET_I386)
    /* to user mode (CPL 3; CPL 1 goes on to the C function, which tests it) */
    TCGv_i32 hf = tcg_temp_new_i32();

    tcg_gen_ld_i32(hf, tcg_env, offsetof(CPUX86State, hflags));
    tcg_gen_brcondi_i32(TCG_COND_TSTEQ, hf, 1, done);
    if (P->key_form == PANDA_TASK_KEY_WORD) {
        slow = gen_new_label();
        sc_gen_word(ka, h, slow);
    } else {
        kb = tcg_temp_new_i64();
#if TARGET_LONG_BITS == 64
        tcg_gen_ld_i64(ka, tcg_env, offsetof(CPUX86State, cr[3]));
        tcg_gen_ld_i64(kb, tcg_env, offsetof(CPUX86State, regs[R_ESP]));
#else
        tcg_gen_ld32u_i64(ka, tcg_env, offsetof(CPUX86State, cr[3]));
        tcg_gen_ld32u_i64(kb, tcg_env, offsetof(CPUX86State, regs[R_ESP]));
#endif
        tcg_gen_andi_i64(ka, ka, 0x000ffffffffff000ull);
        tcg_gen_xor_i64(h, ka, kb);
        tcg_gen_muli_i64(h, h, SC_HASH_K);
    }
#elif defined(TARGET_AARCH64)
    /* to EL0 in AArch64 (PSTATE.M 0: EL0t; a return to AArch32 leaves PSTATE at EL1h) */
    TCGv_i32 ps = tcg_temp_new_i32();

    tcg_gen_ld_i32(ps, tcg_env, offsetof(CPUARMState, pstate));
    if (P->a32) {
        slow = gen_new_label();
        tcg_gen_brcondi_i32(TCG_COND_TSTNE, ps, PSTATE_M, slow);
    } else {
        tcg_gen_brcondi_i32(TCG_COND_TSTNE, ps, PSTATE_M, done);
    }
    if (P->key_form == PANDA_TASK_KEY_REG) {
        tcg_gen_ld_i64(ka, tcg_env, offsetof(CPUARMState, sp_el[1]));
        tcg_gen_muli_i64(h, ka, SC_HASH_K);
    } else {
        kb = tcg_temp_new_i64();
        tcg_gen_ld_i64(ka, tcg_env, offsetof(CPUARMState, cp15.ttbr0_el[1]));
        tcg_gen_andi_i64(ka, ka, 0x0000fffffffffffeull);
        tcg_gen_ld_i64(kb, tcg_env, offsetof(CPUARMState, xregs[31]));
        tcg_gen_xor_i64(h, ka, kb);
        tcg_gen_muli_i64(h, h, SC_HASH_K);
    }
#else
    sc_gen_not_user(done);
    if (P->key_form == PANDA_TASK_KEY_CALL) {
        kb = tcg_temp_new_i64();
        sc_gen_call_key(ka, kb);
        tcg_gen_xor_i64(h, ka, kb);
        tcg_gen_muli_i64(h, h, SC_HASH_K);
    } else {
#ifdef SC_KEY_WORD
    slow = gen_new_label();
    sc_gen_word(ka, h, slow);
#elif defined(SC_KEY_REG)
#if SC_TASK_REG_BITS == 64
    tcg_gen_ld_i64(ka, tcg_env, SC_TASK_REG_OFF);
#else
    tcg_gen_ld32u_i64(ka, tcg_env, SC_TASK_REG_OFF);
#endif
    tcg_gen_muli_i64(h, ka, SC_HASH_K);
#endif
    }
#endif
    tcg_gen_shri_i64(h, h, 64 - P->sets_log - SC_SET_SHIFT);
    tcg_gen_andi_i64(h, h, ~(uint64_t)((1u << SC_SET_SHIFT) - 1));
    tcg_gen_trunc_i64_ptr(p, h);
    tcg_gen_ld8u_i32(c, sc_gen_addr(p, &off), off);
    if (P->child) {
        TCGv_i32 wn = tcg_temp_new_i32();

        tcg_gen_ld8u_i32(wn, tcg_constant_ptr(P->watch_n), 0);
        tcg_gen_or_i32(c, c, wn);
    }
    tcg_gen_brcondi_i32(TCG_COND_EQ, c, 0, done);
    if (kb) {
        tcg_gen_call3(sc_ret_call_info.func, &sc_ret_call_info, NULL, tcgv_ptr_temp(tcg_env),
                      tcgv_i64_temp(ka), tcgv_i64_temp(kb));
    } else {
        tcg_gen_call2(sc_ret_task_info.func, &sc_ret_task_info, NULL, tcgv_ptr_temp(tcg_env),
                      tcgv_i64_temp(ka));
    }
    if (slow) {
        tcg_gen_br(done);
        gen_set_label(slow);
#if defined(TARGET_AARCH64)
        /* not EL0t: to AArch32 EL0 (env->aarch64 0, CPSR mode USR) goes on, in C. A temp of
         * its own: reusing c would make it live across the branch (a spill on the fast path) */
        TCGv_i32 m = tcg_temp_new_i32();

        tcg_gen_ld_i32(m, tcg_env, offsetof(CPUARMState, aarch64));
        tcg_gen_brcondi_i32(TCG_COND_NE, m, 0, done);
        tcg_gen_ld_i32(m, tcg_env, offsetof(CPUARMState, uncached_cpsr));
        tcg_gen_andi_i32(m, m, CPSR_M);
        tcg_gen_brcondi_i32(TCG_COND_NE, m, ARM_CPU_MODE_USR, done);
#endif
        tcg_gen_call1(sc_ret_slow_info.func, &sc_ret_slow_info, NULL,
                      tcgv_ptr_temp(tcg_env));
    }
    gen_set_label(done);
}

/* --- Declarations and wants ---------------------------------------------------------------- */

static void *sc_alloc_low(size_t bytes)
{
#if defined(__x86_64__) && defined(MAP_32BIT)
    /* below 2 GiB: translated code reaches it with one displacement */
    void *p = mmap(NULL, bytes, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS | MAP_32BIT,
                   -1, 0);

    if (p != MAP_FAILED) {
        return p;
    }
#endif
    return g_malloc0(bytes);
}

static void sc_flush(void)
{
    panda_do_flush_tb();
}

/* The vCPU this thread queued sc_drop_work on, its own, until that work starts */
static __thread CPUState *sc_drop_queued_self;

/* Exclusive work: no vCPU is executing translated code */
static void sc_drop_work(CPUState *cpu, run_on_cpu_data unused)
{
    if (sc_drop_queued_self == cpu) {
        sc_drop_queued_self = NULL;
    }
    panda_syscall_pair_flushing(cpu);
}

/*
 * After an arm or disarm whose return sites are translated already: the drop, in exclusive work
 * queued as panda_do_flush_tb queues a flush (on the asking vCPU, which runs no more guest code
 * until it has run; from outside a vCPU, on every vCPU, so that none runs guest code first), but
 * without the flush. Every vCPU then reads the new P->armed: the exclusive section orders it.
 */
static void sc_drop_ask(void)
{
    CPUState *self = current_cpu, *cpu;

    if (!first_cpu || !tcg_enabled()) {
        return;
    }
    smp_mb();                           /* ordered after the arm or disarm */
    RCU_READ_LOCK_GUARD();
    if (!self || !qemu_cpu_is_self(self)) {
        CPU_FOREACH(cpu) {
            async_safe_run_on_cpu(cpu, sc_drop_work, RUN_ON_CPU_NULL);
        }
    } else if (sc_drop_queued_self != self) {
        sc_drop_queued_self = self;
        async_safe_run_on_cpu(self, sc_drop_work, RUN_ON_CPU_NULL);
    }
}

/*
 * A call the drop keeps: while armed, one a vCPU that asked for the arm entered after asking
 * (its entry count at least arm_from), or the call it entered last before asking (arm_keep):
 * kept at its entry, or late from the entry callback that asked.
 * That vCPU stops at the end of the block that asked (an entry ends its block) and runs no
 * guest code until the drop (in a flush, or in sc_drop_work): such a call's return can only
 * come through armed return sites (it set P->armed itself before). Any other call pending at
 * the drop was entered before it and may have returned unseen (through code translated before
 * the flush, or a return site that read P->armed before the arm), so it is dropped.
 */
static bool sc_drop_keeps(ScState *P, uint64_t id)
{
    unsigned k = id & 0xff & (SC_VCPUS - 1);

    return P->nret && id && P->arm_from[k] &&
        ((id >> 8) >= P->arm_from[k] || P->arm_keep[k] == id);
}

/*
 * Under P->lock, in the exclusive work after an arm or disarm (the flush that translates the
 * return sites, or sc_drop_work): every pending call dropped, without a return, but those
 * sc_drop_keeps names. Returns made while they were not armed were not seen, so a call kept
 * before could otherwise take a later return of its key at its address. Every call entered after
 * the drop returns through sites that read the new P->armed (the exclusive section orders it),
 * so no call is dropped whose return the armed sites would see.
 */
static void sc_drop(ScState *P, CPUState *cpu)
{
    uint64_t n = 0;

    for (unsigned s = 0; s < 1u << P->sets_log; s++) {
        ScSet *S = &P->sets[s];

        if (!qatomic_read(&S->cnt)) {
            continue;
        }
        for (unsigned w = 0; w < SC_WAYS; w++) {
            if (S->tag[w] && !sc_drop_keeps(P, sc_rec(P, s, w)->c.id)) {
                qatomic_set(&S->tag[w], 0);
                qatomic_dec(&S->cnt);
                n++;
            }
        }
    }
    for (unsigned i = 0; i < SC_WATCH; i++) {
        if (P->watch[i].r && !sc_drop_keeps(P, P->watch[i].id)) {
            P->watch[i].r = NULL;
            qatomic_dec(P->watch_n);
        }
    }
    for (unsigned k = 0; k < SC_VCPUS; k++) {
        P->v[k].dlv = NULL;
    }
    memset(P->arm_from, 0, sizeof(P->arm_from));
    memset(P->arm_keep, 0, sizeof(P->arm_keep));
    P->drop = false;
    sc_vcpu(P, cpu ? cpu : first_cpu)->st.evicted += n;
}

/* Exclusive, as a panda flush starts (panda_flush_tb_work) or in sc_drop_work: an arm or disarm
 * asked before has its pending calls dropped in that exclusive section. */
void panda_syscall_pair_flushing(CPUState *cpu)
{
    ScState *P = qatomic_read(&sc);

    if (!P || !qatomic_read(&P->drop)) {
        return;
    }
    QEMU_LOCK_GUARD(&P->lock);
    if (P->drop) {
        sc_drop(P, cpu);
    }
}

/*
 * Under P->lock, at an arm or disarm: the next drop work or flush drops (sc_drop_ask or sc_flush
 * asks for it after this).
 * An arm asked from a vCPU (an entry callback, a hook) notes the vCPU's entry count, and its
 * latest call as arm_keep: kept at its entry (the returns were armed then, and a disarm since
 * has not been dropped), that call has not returned through a site that missed it, so it is
 * still waiting for its return. Notes of other vCPUs stay: until that drop, those vCPUs run no
 * guest code.
 */
static void sc_rearm_ask(ScState *P, bool arm)
{
    if (!first_cpu || !tcg_enabled()) {
        return;
    }
    if (arm && current_cpu) {
        unsigned k = current_cpu->cpu_index & (SC_VCPUS - 1);
        uint64_t ids = sc_vcpu(P, current_cpu)->ids;

        P->arm_from[k] = ids + 1;
        P->arm_keep[k] = ids ? ids << 8 | (current_cpu->cpu_index & 0xff) : 0;
    }
    qatomic_set(&P->drop, true);
}

bool panda_syscall_consumer(void *owner, PandaSyscallFn fn, void *ctx, uint32_t data_size)
{
    ScState *P;
    const char *e = getenv("PANDA_SYSCALL_PAIR_SETS_LOG");
    unsigned sets_log = SC_SETS_LOG;

    /* (plugins load before the accelerator: under KVM nothing ever reaches the sites) */
    if (!owner || !fn || data_size > SC_DATA_MAX) {
        return false;
    }
    if (current_machine && current_machine->smp.max_cpus > SC_VCPUS) {
        error_report("syscall pairing: more than %d vCPUs", SC_VCPUS);
        return false;
    }
    P = qatomic_read(&sc);
    if (P && P->owner) {
        return P->owner == owner && P->fn == fn && P->ctx == ctx && P->data_size == data_size;
    }
    if (e && *e) {
        /* a smaller pending set (tests: a set full of calls, eviction) */
        sets_log = MIN(MAX(atoi(e), 0), 16);
    }
    /*
     * 64-byte aligned, so that v[] (QEMU_ALIGNED) starts a line: with malloc's 16 bytes, v[0]'s
     * first line also held fields every entry and return reads, and vCPU 0's writes took that
     * line from every other vCPU on each call.
     */
    P = qemu_memalign(64, sizeof(ScState));
    memset(P, 0, sizeof(*P));
    qemu_mutex_init(&P->lock);
    P->owner = owner;
    P->fn = fn;
    P->ctx = ctx;
    P->data_size = data_size;
    P->slot_stride = sizeof(PandaSyscallCall) + ROUND_UP(data_size, 8);
    P->stride = ROUND_UP(sizeof(ScRec) + ROUND_UP(data_size, 8), 64);
    P->key_form = PANDA_TASK_KEY_CALL;
    P->sets_log = sets_log;
    P->sshift = 64 - SC_SET_SHIFT - sets_log;
    P->rmul = P->stride * SC_WAYS >> SC_SET_SHIFT;
    P->sets = sc_alloc_low(sizeof(ScSet) << sets_log);
    memset(P->sets, 0, sizeof(ScSet) << sets_log);
    P->recs = qemu_memalign(64, P->stride * SC_WAYS << sets_log);
    memset(P->recs, 0, P->stride * SC_WAYS << sets_log);
    P->slots = g_malloc0(P->slot_stride * SC_VCPUS);
    P->cslots = g_malloc0(P->slot_stride * SC_VCPUS);
    P->kc = sc_alloc_low(sizeof(ScKey) * SC_VCPUS);
    P->watch_n = sc_alloc_low(64);
    *P->watch_n = 0;
    P->armed = P->watch_n + 1;
    *P->armed = 0;
    for (unsigned k = 0; k < SC_VCPUS; k++) {
        P->kc[k].kval = SC_KVAL_NONE;
        P->kc[k].kword = &sc_zero_word;
        P->v[k].slot = (PandaSyscallCall *)(P->slots + k * P->slot_stride);
    }
    qatomic_store_release(&sc, P);
    return true;
}

bool sc_task_key_valid(const PandaTaskKeyDecl *d)
{
    /* the target's task key form and register (a WORD key needs its resolver) */
    return d && d->size >= sizeof(*d) && SC_TASK_FORM != PANDA_TASK_KEY_NONE &&
           d->form == SC_TASK_FORM && d->reg == (uint32_t)SC_TASK_REG &&
           (d->form != PANDA_TASK_KEY_WORD || d->resolve);
}

static void sc_key_set(ScState *P, const PandaTaskKeyDecl *d, const PandaTaskLocator *src)
{
    P->key_form = d ? d->form : PANDA_TASK_KEY_CALL;
    P->key_reg = d ? d->reg : 0;
    P->resolve = d ? d->resolve : NULL;
    P->rctx = d ? d->ctx : NULL;
    P->key_src = src;
}

bool panda_task_key_declare(void *owner, const PandaTaskKeyDecl *d)
{
    ScState *P = qatomic_read(&sc);

    if (!P || P->owner != owner || !d || d->size < sizeof(*d) || panda_sc_forms) {
        return false;
    }
    if (d->form == PANDA_TASK_KEY_CALL) {
        sc_key_set(P, NULL, NULL);
    } else if (sc_task_key_valid(d)) {
        sc_key_set(P, d, NULL);
    } else {
        return false;
    }
    P->key_own = true;
    return true;
}

/* The first ABI: the registered locator's key, unless the consumer declared its own */
static void sc_key_adopt(ScState *P)
{
    const PandaTaskLocator *l = panda_task_locator_get();

    if (!P->key_own && !P->key_src && l && l->key.form != PANDA_TASK_KEY_NONE &&
        sc_task_key_valid(&l->key)) {
        sc_key_set(P, &l->key, l);
    }
}

void sc_task_locator_dropped(const PandaTaskLocator *l)
{
    ScState *P = qatomic_read(&sc);

    if (!P || P->key_src != l) {
        return;
    }
    /* vCPUs stopped: no code runs that reads the key; the calls kept under it cannot pair */
    sc_key_set(P, NULL, NULL);
    panda_syscall_pair_reset();
    sc_flush();
}

static uint8_t *sc_set_copy(const uint8_t *set, uint32_t nbits)
{
    return set ? g_memdup2(set, nbits / 8 + 1) : NULL;
}

int panda_syscall_abi_declare(void *owner, const PandaSyscallAbi *a)
{
    static const uint8_t std_args[6] =
#if defined(TARGET_I386)
        { 7, 6, 2, 10, 8, 9 };          /* RDI RSI RDX R10 R8 R9 */
#elif defined(TARGET_RISCV)
        { 10, 11, 12, 13, 14, 15 };     /* a0-a5 */
#elif defined(TARGET_MIPS)
        { 4, 5, 6, 7, 8, 9 };           /* $a0-$a5 (n64) */
#elif defined(TARGET_PPC)
        { 3, 4, 5, 6, 7, 8 };
#elif defined(TARGET_LOONGARCH64)
        { 4, 5, 6, 7, 8, 9 };           /* $a0-$a5 */
#else
        { 0, 1, 2, 3, 4, 5 };
#endif
    ScState *P = qatomic_read(&sc);
    unsigned form;
    ScAbi *A;
    uint32_t forms;

    if (!P || P->owner != owner || !a || a->size < sizeof(*a) ||
        a->form >= PANDA_SYSCALL_FORM_COUNT || !a->nbits || a->nbits > 65536 ||
        a->nargs > 6 || a->id > 255 || (a->nr_width != 32 && a->nr_width != 64) ||
        a->ret_skip > 15) {
        return -1;
    }
    form = a->form;
    if (!(SC_FORMS & (1u << form)) || (a->err_flag && a->err_flag != PANDA_SYSCALL_ERR_PPC_SO &&
                                       !(a->err_flag & 0x80))) {
        return -1;                      /* not a form of this target's */
    }
    QEMU_LOCK_GUARD(&P->lock);
    if (P->abi[form] || P->by_id[a->id]) {
        return -1;
    }
    if (!panda_sc_forms) {
        sc_key_adopt(P);
    }
    A = g_new0(ScAbi, 1);
    A->abi = *a;
    A->abi.noreturn = sc_set_copy(a->noreturn, a->nbits);
    A->abi.ctx_replace = sc_set_copy(a->ctx_replace, a->nbits);
    A->abi.shared_child = sc_set_copy(a->shared_child, a->nbits);
    A->want = sc_alloc_low(a->nbits + 1);
    memset(A->want, 0, a->nbits + 1);
    A->route = g_new(ScRoute, a->nbits + 1);
    for (uint32_t i = 0; i <= a->nbits; i++) {
        A->route[i] = (ScRoute){ { P->fn, P->fn }, P->ctx };
    }
    A->mask = sc_form_64(form) ? UINT64_MAX : UINT32_MAX;
    /* the fast entry functions read the target's standard layout */
    A->std = SC_HAS_STD && form == SC_TCG_FORM && A->mask == SC_STD_MASK &&
             a->nargs == SC_STD_NARGS && !memcmp(a->arg_reg, std_args, SC_STD_NARGS) &&
             a->nr_reg == SC_STD_NR && a->ret_reg == SC_STD_RET && !a->ret_skip;
    /* the other layouts: a table of the argument registers, if no argument is in memory */
    A->regs = true;
    for (unsigned k = 0; k < 6; k++) {
        unsigned size = 0;

        if (k >= a->nargs) {
            continue;                   /* aoff 0, amask 0: the argument is 0 */
        }
        if (a->arg_reg[k] & 0x80) {
            A->regs = false;
            break;
        }
        A->aoff[k] = sc_reg_off(form, a->arg_reg[k], &size);
        A->aw4 = size == 4;
        A->amask[k] = A->mask;
    }
    if (a->shared_child) {
        P->child = true;
    }
    if (form == PANDA_SYSCALL_FORM_A32_SVC) {
        P->a32 = true;
    }
    P->by_id[a->id] = A;
    qatomic_store_release(&P->abi[form], A);
    forms = panda_sc_forms | (1u << form);
    qatomic_set(&panda_sc_forms, forms);
    sc_flush();
    return form;
}

void panda_syscall_want(int abi, int64_t nr, uint32_t want)
{
    ScState *P = qatomic_read(&sc);
    ScAbi *A;
    uint64_t i;
    unsigned old;
    bool arm = false, disarm = false, sites = false;

    if (!P || abi < 0 || abi >= PANDA_SYSCALL_FORM_COUNT || !(A = qatomic_read(&P->abi[abi]))) {
        return;
    }
    i = sc_index(&A->abi, nr);
    want &= SC_W_ENTRY | SC_W_RET;
    if (sc_bit(A->abi.noreturn, i)) {
        want &= ~SC_W_RET;
    }
    if (want && sc_bit(A->abi.shared_child, i)) {
        want |= SC_W_CHILD;
    }
    if (want && sc_bit(A->abi.ctx_replace, i)) {
        want |= SC_W_CTX;
    }
    old = qatomic_read(&A->want[i]);
    if (old == want) {
        return;
    }
    qemu_mutex_lock(&P->lock);
    old = A->want[i];
    qatomic_set(&A->want[i], want);
    if ((want & SC_W_RET) && !(old & SC_W_RET)) {
        arm = P->nret++ == 0;
    } else if (!(want & SC_W_RET) && (old & SC_W_RET)) {
        disarm = --P->nret == 0;
    }
    if (arm || disarm) {
        qatomic_set(P->armed, arm);
        sc_rearm_ask(P, arm);
        /* the first arm translates the return sites; later ones only flip P->armed */
        sites = arm && !panda_sc_ret_sites;
        if (sites) {
            qatomic_set(&panda_sc_ret_sites, true);
        }
    }
    qemu_mutex_unlock(&P->lock);
    if (sites) {
        sc_flush();
    } else if (arm || disarm) {
        sc_drop_ask();
    }
}

void panda_syscall_route(int abi, int64_t nr, PandaSyscallFn enter, PandaSyscallFn ret,
                         void *ctx)
{
    ScState *P = qatomic_read(&sc);
    ScAbi *A;
    ScRoute *R;

    if (!P || abi < 0 || abi >= PANDA_SYSCALL_FORM_COUNT || !(A = qatomic_read(&P->abi[abi]))) {
        return;
    }
    R = &A->route[sc_index(&A->abi, nr)];
    QEMU_LOCK_GUARD(&P->lock);
    R->ctx = enter || ret ? ctx : P->ctx;
    qatomic_set(&R->fn[0], enter ? enter : P->fn);
    qatomic_set(&R->fn[1], ret ? ret : P->fn);
}


void panda_syscall_consumer_release(void *owner)
{
    ScState *P = qatomic_read(&sc);

    if (!P || P->owner != owner) {
        return;
    }
    qatomic_set(&panda_sc_forms, 0);
    qatomic_set(&panda_sc_ret_sites, false);
    /*
     * The vCPUs are paused: each flushes the translated code before it executes another block
     * (panda_do_flush_tb queues the flush on every vCPU), so no block translated with the
     * consumer's sites runs after this. The old state stays allocated: a reader outside the
     * vCPUs (panda_syscall_stats, panda_syscall_route) may still hold it.
     */
    qatomic_store_release(&sc, NULL);
    sc_flush();
}

/* Reset, snapshot load, fast restore (vCPUs stopped): every pending call and key cache goes */
void panda_syscall_pair_reset(void)
{
    ScState *P = qatomic_read(&sc);

    if (!P) {
        return;
    }
    QEMU_LOCK_GUARD(&P->lock);
    memset(P->sets, 0, sizeof(ScSet) << P->sets_log);
    memset(P->watch, 0, sizeof(P->watch));
    qatomic_set(P->watch_n, 0);
    for (unsigned k = 0; k < SC_VCPUS; k++) {
        qatomic_set(&P->kc[k].kword, &sc_zero_word);
        qatomic_set(&P->kc[k].kval, SC_KVAL_NONE);
        P->v[k].dlv = NULL;
        P->v[k].fail_base = 0;
        P->v[k].retry = 0;
    }
}

void panda_syscall_stats(PandaSyscallStats *out)
{
    ScState *P = qatomic_read(&sc);
    uint64_t *o = (uint64_t *)out;

    memset(out, 0, sizeof(*out));
    if (!P) {
        return;
    }
    for (unsigned c = 0; c < SC_VCPUS; c++) {
        const uint64_t *s = (const uint64_t *)&P->v[c].st;

        for (unsigned k = 0; k < sizeof(*out) / sizeof(uint64_t); k++) {
            o[k] += s[k];
        }
        out->entries += qatomic_read(&P->v[c].ids);
    }
    out->pending = 0;
    for (unsigned s = 0; s < 1u << P->sets_log; s++) {
        out->pending += qatomic_read(&P->sets[s].cnt);
    }
}

#else /* !SC_TARGET */

bool panda_syscall_consumer(void *owner, PandaSyscallFn fn, void *ctx, uint32_t data_size)
{
    return false;
}
void panda_syscall_consumer_release(void *owner) {}
int panda_syscall_abi_declare(void *owner, const PandaSyscallAbi *abi) { return -1; }
void panda_syscall_want(int abi, int64_t nr, uint32_t want) {}
bool panda_task_key_declare(void *owner, const PandaTaskKeyDecl *decl) { return false; }
bool sc_task_key_valid(const PandaTaskKeyDecl *d) { return false; }
void sc_task_locator_dropped(const PandaTaskLocator *l) {}
uint32_t panda_task_key(CPUState *cpu, uint64_t *key) { return PANDA_TASK_KEY_NONE; }
void panda_syscall_stats(PandaSyscallStats *out) { memset(out, 0, sizeof(*out)); }
void panda_syscall_route(int abi, int64_t nr, PandaSyscallFn enter, PandaSyscallFn ret,
                         void *ctx) {}
void panda_sc_enter_c(CPUState *cpu, unsigned form, uint64_t pc, uint32_t len) {}
void panda_syscall_pair_reset(void) {}
void panda_syscall_pair_flushing(CPUState *cpu) {}

#endif /* SC_TARGET */
