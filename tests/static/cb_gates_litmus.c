/*
 * Litmus test of the per-vCPU block gates (panda_qemu_plugin_helpers.c) under ThreadSanitizer, on
 * host threads. cb_gates_litmus.py copies gate_all, gate_mask, gate_lock, gate_scan, gate_write,
 * panda_block_gates_cpu and panda_block_gates_update out of the engine source, unchanged, into
 * gates_extracted.h; this file supplies the few QEMU and engine definitions they use.
 *
 * Writers, as in the engine: each vCPU thread changes its own process filter mask (pf_set: store
 * the mask, then panda_block_gates_cpu), and one thread changes callbacks (enable state and
 * process filters, under the callback lock) and calls panda_block_gates_update. Each round starts
 * all of them together from a barrier, so a vCPU's gate write races the update's; after the round
 * every vCPU's gate byte must equal the gates its final mask and the final callbacks call for:
 *   ENTRY (END): an enabled entry (end) callback is unfiltered or its filter meets the mask;
 *   SPLIT: any block callback is enabled.
 *
 * Usage: cb_gates_litmus VCPUS ROUNDS SEED
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */
#include <inttypes.h>
#include <pthread.h>
#include <sched.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

/* Relaxed, as in include/qemu/atomic.h. Loads sometimes yield first, which widens the windows
 * between a writer's reads and its store, where a protocol without the lock goes wrong. */
static __thread unsigned yield_state = 1;
static inline void litmus_yield(void)
{
    yield_state = yield_state * 1103515245 + 12345;
    if (((yield_state >> 16) & 7) == 0) {
        sched_yield();
    }
}
#define qatomic_read(p)   (litmus_yield(), __atomic_load_n(p, __ATOMIC_RELAXED))
#define qatomic_set(p, v) __atomic_store_n(p, v, __ATOMIC_RELAXED)

/* QemuSpin (include/qemu/thread.h): test-and-set acquire, release store. */
typedef struct { int value; } QemuSpin;
static inline void qemu_spin_lock(QemuSpin *s)
{
    while (__atomic_exchange_n(&s->value, 1, __ATOMIC_ACQUIRE)) {
        while (__atomic_load_n(&s->value, __ATOMIC_RELAXED)) {
            sched_yield();
        }
    }
}
static inline void qemu_spin_unlock(QemuSpin *s)
{
    __atomic_store_n(&s->value, 0, __ATOMIC_RELEASE);
}

#define MAX_VCPUS 16
typedef struct CPUState {
    int cpu_index;
    uint8_t plugin_tb_gates;
    struct CPUState *next;
} CPUState;
static CPUState cpus[MAX_VCPUS];
static CPUState *first_cpu;
#define CPU_FOREACH(c) for ((c) = first_cpu; (c); (c) = (c)->next)
#define WITH_RCU_READ_LOCK_GUARD()

/* The process filter state (panda_proc.c): one mask per vCPU, written on its own thread. */
static uint64_t vcpu_mask[MAX_VCPUS];
static uint64_t panda_proc_filter_mask(CPUState *cpu)
{
    return qatomic_read(&vcpu_mask[cpu->cpu_index]);
}

/* The callback lists (callbacks.c, callbacks-int.h): fixed nodes, toggled in place. */
typedef enum {
    PANDA_CB_START_BLOCK_EXEC, PANDA_CB_BEFORE_BLOCK_EXEC, PANDA_CB_BEFORE_BLOCK_EXEC_INVALIDATE_OPT,
    PANDA_CB_END_BLOCK_EXEC, PANDA_CB_AFTER_BLOCK_EXEC, PANDA_CB_LAST
} panda_cb_type;
typedef struct panda_cb_list {
    struct panda_cb_list *next;
    bool enabled;
} panda_cb_list;
typedef struct PandaCallbackEntry {
    panda_cb_list cb;
    uint64_t proc_mask;
} PandaCallbackEntry;
static panda_cb_list *panda_cbs[PANDA_CB_LAST];

#define PANDA_BLOCK_SLOTS 1024
#define PANDA_BLOCK_GATE_ENTRY 1
#define PANDA_BLOCK_GATE_END   2
#define PANDA_BLOCK_GATE_SPLIT 4

#include "gates_extracted.h"

#define NODES 2                         /* per callback type */
static PandaCallbackEntry nodes[PANDA_CB_LAST][NODES];
static pthread_mutex_t cbs_lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_barrier_t start, done;
static int nvcpus, rounds;
static unsigned seed0;

/* Masks use 3 filter bits, so matches and misses are both frequent. */
static uint64_t rnd_mask(unsigned *s)
{
    return rand_r(s) & 7;
}

static void *vcpu_thread(void *arg)
{
    CPUState *cpu = arg;
    unsigned s = seed0 * 977 + cpu->cpu_index;

    for (int r = 0; r < rounds; r++) {
        uint64_t m = rnd_mask(&s);
        pthread_barrier_wait(&start);
        if (m != vcpu_mask[cpu->cpu_index]) {
            /* pf_set */
            qatomic_set(&vcpu_mask[cpu->cpu_index], m);
            panda_block_gates_cpu(cpu);
        }
        pthread_barrier_wait(&done);
        pthread_barrier_wait(&done);    /* main checks */
    }
    return NULL;
}

static void *update_thread(void *arg)
{
    unsigned s = seed0 * 31 + 7;

    for (int r = 0; r < rounds; r++) {
        int t = rand_r(&s) % PANDA_CB_LAST, n = rand_r(&s) % NODES, op = rand_r(&s) % 3;
        pthread_barrier_wait(&start);
        pthread_mutex_lock(&cbs_lock);
        PandaCallbackEntry *e = &nodes[t][n];
        if (op == 0) {
            qatomic_set(&e->cb.enabled, !e->cb.enabled);
        } else {
            qatomic_set(&e->proc_mask, op == 1 ? 0 : rnd_mask(&s));
        }
        panda_block_gates_update();
        pthread_mutex_unlock(&cbs_lock);
        pthread_barrier_wait(&done);
        pthread_barrier_wait(&done);
    }
    return NULL;
}

static uint8_t expected(CPUState *cpu)
{
    uint64_t pm = vcpu_mask[cpu->cpu_index];
    uint8_t g = 0;
    for (int t = 0; t < PANDA_CB_LAST; t++) {
        uint8_t bit = t <= PANDA_CB_BEFORE_BLOCK_EXEC_INVALIDATE_OPT ? PANDA_BLOCK_GATE_ENTRY
                                                                      : PANDA_BLOCK_GATE_END;
        for (int n = 0; n < NODES; n++) {
            if (nodes[t][n].cb.enabled) {
                g |= PANDA_BLOCK_GATE_SPLIT;
                if (!nodes[t][n].proc_mask || (nodes[t][n].proc_mask & pm)) {
                    g |= bit;
                }
            }
        }
    }
    return g;
}

int main(int argc, char **argv)
{
    if (argc != 4) {
        fprintf(stderr, "usage: %s VCPUS ROUNDS SEED\n", argv[0]);
        return 2;
    }
    nvcpus = atoi(argv[1]);
    rounds = atoi(argv[2]);
    seed0 = atoi(argv[3]);
    if (nvcpus < 1 || nvcpus > MAX_VCPUS) {
        return 2;
    }
    for (int t = 0; t < PANDA_CB_LAST; t++) {
        for (int n = 0; n < NODES; n++) {
            nodes[t][n].cb.next = n + 1 < NODES ? &nodes[t][n + 1].cb : NULL;
        }
        panda_cbs[t] = &nodes[t][0].cb;
    }
    for (int i = nvcpus - 1; i >= 0; i--) {
        cpus[i].cpu_index = i;
        cpus[i].next = first_cpu;
        first_cpu = &cpus[i];
    }
    pthread_barrier_init(&start, NULL, nvcpus + 2);
    pthread_barrier_init(&done, NULL, nvcpus + 2);
    pthread_t th[MAX_VCPUS + 1];
    for (int i = 0; i < nvcpus; i++) {
        pthread_create(&th[i], NULL, vcpu_thread, &cpus[i]);
    }
    pthread_create(&th[nvcpus], NULL, update_thread, NULL);

    long bad = 0, opened = 0, closed = 0;
    for (int r = 0; r < rounds; r++) {
        pthread_barrier_wait(&start);
        pthread_barrier_wait(&done);
        for (int i = 0; i < nvcpus; i++) {
            uint8_t want = expected(&cpus[i]), got = cpus[i].plugin_tb_gates;
            if (want != got) {
                if (bad++ < 10) {
                    printf("round %d vCPU %d: gates %u, want %u (mask %#" PRIx64 ")\n",
                           r, i, got, want, vcpu_mask[i]);
                }
            }
            opened += (got & PANDA_BLOCK_GATE_ENTRY) != 0;
            closed += (got & (PANDA_BLOCK_GATE_ENTRY | PANDA_BLOCK_GATE_SPLIT))
                      == PANDA_BLOCK_GATE_SPLIT;
        }
        pthread_barrier_wait(&done);
    }
    for (int i = 0; i <= nvcpus; i++) {
        pthread_join(th[i], NULL);
    }
    printf("%d rounds, %d vCPUs: %ld wrong gate bytes; entry open %ld, closed by a filter %ld\n",
           rounds, nvcpus, bad, opened, closed);
    return bad || !opened || !closed ? 1 : 0;
}
