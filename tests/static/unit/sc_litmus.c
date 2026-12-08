/*
 * Host-thread litmus test of the pending-call store's lock-free protocol: the engine's own
 * sc_claim, sc_find, sc_take, sc_child, sc_watch_add/del and sc_pinned (copied out of
 * syscall-pair.c by extract.py, unchanged), driven by vCPU threads that keep, return and evict
 * calls, and by child threads that copy watched calls. Built with -fsanitize=thread by
 * tests/static/sc_litmus.py.
 *
 * The entry and return sequences around those functions follow sc_keep_k / sc_keep (claim,
 * fill under BUSY, pin with dlv, publish, entry delivery writes the data) and sc_return_full
 * (find, take, check the key, deliver, pop).
 *
 * Checked, besides ThreadSanitizer's reports:
 *   - every kept call is either returned to its owner or evicted, exactly once;
 *   - a record the owner took holds the owner's call, untorn (id, args and data agree);
 *   - an evicted record was not being written by another vCPU's entry delivery (the dlv pin):
 *     its data is complete when the evicting vCPU takes it over;
 *   - a child's copy (sc_child) is untorn;
 *   - at the end every set's count equals its non-empty ways.
 *
 * usage: sc_litmus THREADS KEYS ITERS SETS_LOG CHILD_THREADS
 * SPDX-License-Identifier: GPL-2.0-or-later
 */
#include "compat.h"
#include "panda/syscall-pair.h"

typedef struct CPUArchState {
    uint64_t root;
    int64_t ret;
} CPUArchState;

#define SC_TARGET 1
#include "sc_int.h"

static struct { struct { unsigned max_cpus; } smp; } unit_machine, *current_machine = &unit_machine;
ScState *sc;

static inline uint64_t sc_root(CPUArchState *env) { return env->root; }
static inline int64_t sc_retval(ScAbi *A, CPUArchState *env) { (void)A; return env->ret; }
static inline uint32_t sc_ret_flags(ScAbi *A, CPUState *cpu, PandaSyscallCall *c, int64_t ret)
{
    (void)A; (void)cpu; (void)c; (void)ret;
    return PANDA_SYSCALL_RETURN;
}
static void unit_deliver(CPUState *cpu, PandaSyscallCall *c, int64_t ret, uint32_t flags);
#define sc_deliver(A, cpu, c, ret, flags) unit_deliver(cpu, c, ret, flags)

#include "sc_pair.h"

#define DATA_WORDS 8
#define PC_BASE 0x400000ull
#define ROOT 0x1000ull
#define MAXT 64

static unsigned nthreads, nkeys, iters, nchild;
static uint8_t *evicted[MAXT], *returned[MAXT];  /* per vCPU, by the id's count */
static uint64_t kept_n[MAXT];
static uint64_t children, failures;
static int stop_children;
/* A watched call's fork, done: the address space its child returns in (0: none). Set after the
 * entry delivery, as a child exists only once its parent's call ran. */
static uint64_t forked[MAXT];

#define FAIL(...) do {                                                       \
        if (__atomic_fetch_add(&failures, 1, __ATOMIC_RELAXED) < 20) {       \
            fprintf(stderr, "FAIL: " __VA_ARGS__);                           \
        }                                                                    \
    } while (0)

static uint64_t pattern(uint64_t id, unsigned k)
{
    return id * 0x9e3779b97f4a7c15ull + k;
}

static bool call_ok(const PandaSyscallCall *c)
{
    if (c->args[0] != c->id || c->args[5] != ~c->id) {
        return false;
    }
    for (unsigned k = 0; k < DATA_WORDS; k++) {
        if (c->data[k] != pattern(c->id, k)) {
            return false;
        }
    }
    return true;
}

/* An evicted call's record, as the evicting vCPU finds it: its entry delivery must be over. The
 * only order between that delivery's writes and this read is the dlv pin (a separate function:
 * sc_litmus.supp names it, sc_litmus_pin.py does not). */
static bool __attribute__((noinline)) evicted_ok(const PandaSyscallCall *c)
{
    return call_ok(c);
}

static void unit_deliver(CPUState *cpu, PandaSyscallCall *c, int64_t ret, uint32_t flags)
{
    (void)cpu; (void)ret;
    if (flags & PANDA_SYSCALL_CHILD) {
        if (!call_ok(c)) {
            FAIL("child copy of call %" PRIx64 " is torn\n", c->id);
        }
        __atomic_fetch_add(&children, 1, __ATOMIC_RELAXED);
    }
}

static void mark(uint8_t **a, uint64_t id)
{
    __atomic_store_n(&a[id & 0xff][(id >> 8) - 1], 1, __ATOMIC_RELEASE);
}

static bool marked(uint8_t **a, uint64_t id)
{
    return __atomic_load_n(&a[id & 0xff][(id >> 8) - 1], __ATOMIC_ACQUIRE);
}

/* An entry (wants the return): keep the call, as sc_keep_k then sc_keep do. Its id, or 0. */
static uint64_t enter(ScState *P, CPUState *cpu, CPUArchState *env, uint64_t ka, bool child)
{
    uint64_t hm = sc_mix(ka, 0), tb = sc_tag(hm);
    unsigned s = sc_set(P, hm), way, low;
    ScSet *S = &P->sets[s];
    ScVcpu *v = sc_vcpu(P, cpu);
    ScRec *r;

    if (!qatomic_read(&S->cnt) && qatomic_cmpxchg(&S->tag[0], 0, tb | 2 | SC_BUSY) == 0) {
        qatomic_inc(&S->cnt);
        way = 0;
        low = 2;
    } else {
        uint64_t ev = v->st.evicted;
        int cl = sc_claim(P, cpu, s, tb, ka, 0);

        if (cl < 0) {
            return 0;
        }
        way = cl & 0xff;
        low = cl >> 8;
        r = sc_rec(P, s, way);
        if (v->st.evicted != ev) {
            /* taken over: the evicted call is complete (the dlv pin), and its owner gets it no more */
            if (!evicted_ok(&r->c)) {
                FAIL("evicted call %" PRIx64 " was still being written\n", r->c.id);
            }
            mark(evicted, r->c.id);
        }
    }
    r = sc_rec(P, s, way);
    r->ka = ka;
    r->kb = 0;
    r->rflags = child ? SC_W_CHILD : 0;
    r->usp = 0;
    r->c.id = (++v->ids << 8) | (cpu->cpu_index & 0xff);
    r->c.nr = 1;
    r->c.args[0] = r->c.id;
    r->c.args[5] = ~r->c.id;
    r->c.pc = PC_BASE;
    r->c.len = 2;
    r->c.abi = 0;
    r->c.vcpu = cpu->cpu_index;
    if (child) {
        env->root = ROOT + ((uint64_t)r->c.id << 12);   /* each call's child in its own space */
        sc_watch_add(P, r, env);
    }
    qatomic_set(&v->dlv, r);
    qatomic_store_release(&S->tag[way], tb | low);
    /* the entry delivery: the consumer writes the call's data in the published record */
    for (unsigned k = 0; k < DATA_WORDS; k++) {
        r->c.data[k] = pattern(r->c.id, k);
    }
    kept_n[cpu->cpu_index]++;
    if (child) {
        __atomic_store_n(&forked[cpu->cpu_index], env->root, __ATOMIC_RELEASE);
    }
    return r->c.id;
}

/* The owner's return, as sc_return_full does. */
static void leave(ScState *P, CPUState *cpu, uint64_t ka, uint64_t id)
{
    uint64_t hm = sc_mix(ka, 0), tb = sc_tag(hm), bt;
    unsigned s = sc_set(P, hm);
    uint64_t *T = P->sets[s].tag;
    ScRec *r;
    int best;

    (void)cpu;
    if (!qatomic_read(&P->sets[s].cnt)) {
        goto miss;
    }
    best = sc_find(P, s, tb, ka, 0);
    if (best < 0) {
        goto miss;
    }
    bt = qatomic_read(&T[best]) & ~SC_BUSY;
    r = sc_rec(P, s, best);
    if (!sc_take(P, s, best, bt)) {
        goto miss;
    }
    if (r->ka != ka || r->kb != 0) {
        qatomic_store_release(&T[best], bt);
        goto miss;
    }
    if (r->c.id != id || !call_ok(&r->c)) {
        FAIL("owner of %" PRIx64 " took record of %" PRIx64 " (%s)\n", id, r->c.id,
             r->c.id == id ? "torn" : "another call");
    }
    if (marked(evicted, id)) {
        FAIL("call %" PRIx64 " returned to its owner after it was evicted\n", id);
    }
    if (r->rflags & SC_W_CHILD) {
        sc_watch_del(P, r, r->c.id);
    }
    mark(returned, id);
    qatomic_store_release(&T[best], 0);
    qatomic_dec(&P->sets[s].cnt);
    return;
miss:
    for (unsigned spin = 0; !marked(evicted, id); spin++) {
        if (spin > 10000000) {
            FAIL("call %" PRIx64 " was neither returned nor evicted (lost)\n", id);
            return;
        }
        sched_yield();
    }
}

static ScState *P;

static void *vcpu(void *arg)
{
    CPUState cpu = { .cpu_index = (int)(uintptr_t)arg };
    CPUArchState env = { .root = ROOT, .ret = 0 };
    uint64_t pend[64] = { 0 };
    uint32_t rng = 1 + cpu.cpu_index;

    for (unsigned i = 0; i < iters; i++) {
        for (unsigned k = 0; k < nkeys; k++) {
            uint64_t ka = ((uint64_t)cpu.cpu_index << 32) | (k + 1) << 6;

            rng = rng * 1103515245u + 12345u;
            if (pend[k]) {
                if ((rng >> 16) & 3) {
                    leave(P, &cpu, ka, pend[k]);
                    pend[k] = 0;
                }
            } else {
                pend[k] = enter(P, &cpu, &env, ka, nchild && !((rng >> 16) & 7));
            }
        }
    }
    for (unsigned k = 0; k < nkeys; k++) {
        if (pend[k]) {
            leave(P, &cpu, ((uint64_t)cpu.cpu_index << 32) | (k + 1) << 6, pend[k]);
        }
    }
    return NULL;
}

static void *child(void *arg)
{
    CPUState cpu = { .cpu_index = (int)(uintptr_t)arg };
    CPUArchState env = { .root = ROOT, .ret = 0 };
    uint64_t ka = (uint64_t)cpu.cpu_index << 40;
    unsigned i = cpu.cpu_index;

    while (!__atomic_load_n(&stop_children, __ATOMIC_ACQUIRE)) {
        /* take one fork, from any vCPU, and return in its child (twice: the second is the
         * same child coming back, not delivered again) */
        uint64_t root;

        i = (i + 1) % nthreads;
        root = __atomic_exchange_n(&forked[i], 0, __ATOMIC_ACQUIRE);
        if (!root) {
            sched_yield();
            continue;
        }
        env.root = root;
        ++ka;
        sc_child(P, &cpu, &env, PC_BASE + 2, ka, 0);
        if (sc_child(P, &cpu, &env, PC_BASE + 2, ka, 0)) {
            FAIL("a child's second return at the call's address was delivered again\n");
        }
    }
    return NULL;
}

int main(int argc, char **argv)
{
    pthread_t t[MAXT], c[MAXT];
    unsigned sets_log;
    size_t nsets, nrecs;
    uint64_t kept = 0, lost = 0, both = 0, nret = 0, nev = 0;

    if (argc != 6) {
        fprintf(stderr, "usage: sc_litmus THREADS KEYS ITERS SETS_LOG CHILD_THREADS\n");
        return 2;
    }
    nthreads = atoi(argv[1]);
    nkeys = atoi(argv[2]);
    iters = atoi(argv[3]);
    sets_log = atoi(argv[4]);
    nchild = atoi(argv[5]);
    assert(nthreads + nchild <= MAXT && nkeys <= 64);
    unit_machine.smp.max_cpus = nthreads + nchild;

    P = aligned_alloc(256, (sizeof(ScState) + 255) & ~255ul);
    memset(P, 0, sizeof(*P));
    nsets = 1ul << sets_log;
    P->sets_log = sets_log;
    P->sshift = 58 - sets_log;
    P->stride = (sizeof(ScRec) + DATA_WORDS * 8 + 63) & ~63ul;
    P->rmul = SC_WAYS * P->stride >> SC_SET_SHIFT;
    P->data_size = DATA_WORDS * 8;
    P->slot_stride = sizeof(PandaSyscallCall) + DATA_WORDS * 8;
    nrecs = nsets * SC_WAYS;
    P->sets = aligned_alloc(64, nsets * sizeof(ScSet));
    memset(P->sets, 0, nsets * sizeof(ScSet));
    P->recs = aligned_alloc(64, nrecs * P->stride);
    memset(P->recs, 0, nrecs * P->stride);
    P->cslots = calloc(SC_VCPUS, P->slot_stride);
    P->watch_n = calloc(1, 64);
    P->by_id[0] = calloc(1, sizeof(ScAbi));
    P->child = nchild != 0;
    qemu_mutex_init(&P->lock);
    for (unsigned i = 0; i < nthreads; i++) {
        evicted[i] = calloc(iters * nkeys + 1, 1);
        returned[i] = calloc(iters * nkeys + 1, 1);
    }

    for (unsigned i = 0; i < nchild; i++) {
        pthread_create(&c[i], NULL, child, (void *)(uintptr_t)(nthreads + i));
    }
    for (unsigned i = 0; i < nthreads; i++) {
        pthread_create(&t[i], NULL, vcpu, (void *)(uintptr_t)i);
    }
    for (unsigned i = 0; i < nthreads; i++) {
        pthread_join(t[i], NULL);
    }
    __atomic_store_n(&stop_children, 1, __ATOMIC_RELEASE);
    for (unsigned i = 0; i < nchild; i++) {
        pthread_join(c[i], NULL);
    }

    for (unsigned i = 0; i < nthreads; i++) {
        kept += kept_n[i];
        for (unsigned n = 0; n < kept_n[i]; n++) {
            bool e = evicted[i][n], r = returned[i][n];
            nret += r;
            nev += e;
            lost += !e && !r;
            both += e && r;
        }
    }
    for (size_t s = 0; s < nsets; s++) {
        unsigned used = 0;
        for (unsigned w = 0; w < SC_WAYS; w++) {
            used += P->sets[s].tag[w] != 0;
        }
        if (used != P->sets[s].cnt) {
            FAIL("set %zu: count %u, %u ways in use\n", s, P->sets[s].cnt, used);
        }
    }
    if (*P->watch_n) {
        FAIL("%u child watches left at the end\n", *P->watch_n);
    }
    if (lost || both) {
        FAIL("%" PRIu64 " calls lost, %" PRIu64 " both returned and evicted\n", lost, both);
    }
    printf("threads %u keys %u iters %u sets %zu children-threads %u: kept %" PRIu64
           " returned %" PRIu64 " evicted %" PRIu64 " child copies %" PRIu64 " failures %" PRIu64
           "\n", nthreads, nkeys, iters, nsets, nchild, kept, nret, nev, children, failures);
    return failures ? 1 : 0;
}
