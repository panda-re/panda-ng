/*
 * Event instances against unsubscribe: the engine's panda_subscribe, panda_unsubscribe,
 * panda_event_emit/open/close/drop and their helpers (copied out of panda/src/events.c by
 * extract.py, unchanged), with a small RCU (readers, call_rcu1, a reclaimer thread) in place of
 * QEMU's. Built with -fsanitize=address by tests/static/events_instances.py.
 *
 *   events_stress window   one vCPU opens an instance while the subscription is unsubscribed
 *                          between open's check of `live` and its reference (the hook in
 *                          qatomic_inc, which events.c uses only there, waits for the
 *                          unsubscribe), then closes it after a grace period.
 *   events_stress stress N vCPU threads open and close instances (each inside a read section, the
 *                          instance held across sections as a call's entry and return would),
 *                          and emit, while a plugin thread subscribes and unsubscribes.
 *
 * A use after free shows as an AddressSanitizer report; a reference count that does not come
 * back to its start, or a subscription freed twice, as a failure here.
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */
#include <glib.h>

static void unit_inc_hook(void);
#define UNIT_INC_HOOK(p) unit_inc_hook()
#define UNIT_CMPXCHG_HOOK(p) unit_inc_hook()
#include "compat.h"

/* ---- a small RCU ---- */
struct rcu_head {
    struct rcu_head *next;
    void (*func)(struct rcu_head *head);
};
typedef void RCUCBFunc(struct rcu_head *head);

#define MAXR 64
static struct { unsigned nest; uint64_t gen; } readers[MAXR];
static __thread int my_reader = -1;
static unsigned nreaders;
static pthread_mutex_t rcu_lock = PTHREAD_MUTEX_INITIALIZER;
static struct rcu_head *rcu_queue;
static uint64_t rcu_done, rcu_queued;
static int rcu_stop;

static void rcu_register_thread(void)
{
    my_reader = __atomic_fetch_add(&nreaders, 1, __ATOMIC_SEQ_CST);
}

static void rcu_read_lock(void)
{
    __atomic_fetch_add(&readers[my_reader].nest, 1, __ATOMIC_SEQ_CST);
}

static void rcu_read_unlock(void)
{
    if (__atomic_sub_fetch(&readers[my_reader].nest, 1, __ATOMIC_SEQ_CST) == 0) {
        __atomic_fetch_add(&readers[my_reader].gen, 1, __ATOMIC_SEQ_CST);
    }
}

static void synchronize_rcu(void)
{
    unsigned n = __atomic_load_n(&nreaders, __ATOMIC_SEQ_CST);
    for (unsigned i = 0; i < n; i++) {
        uint64_t g = __atomic_load_n(&readers[i].gen, __ATOMIC_SEQ_CST);
        while (__atomic_load_n(&readers[i].nest, __ATOMIC_SEQ_CST) &&
               __atomic_load_n(&readers[i].gen, __ATOMIC_SEQ_CST) == g) {
            sched_yield();
        }
    }
}

static void call_rcu1(struct rcu_head *head, RCUCBFunc *func)
{
    pthread_mutex_lock(&rcu_lock);
    head->func = func;
    head->next = rcu_queue;
    rcu_queue = head;
    rcu_queued++;
    pthread_mutex_unlock(&rcu_lock);
}

static void *reclaimer(void *arg)
{
    (void)arg;
    while (!__atomic_load_n(&rcu_stop, __ATOMIC_ACQUIRE)) {
        struct rcu_head *h;
        uint64_t n = 0;

        pthread_mutex_lock(&rcu_lock);
        h = rcu_queue;
        rcu_queue = NULL;
        pthread_mutex_unlock(&rcu_lock);
        if (!h) {
            sched_yield();
            continue;
        }
        synchronize_rcu();
        while (h) {
            struct rcu_head *next = h->next;
            h->func(h);
            h = next;
            n++;
        }
        __atomic_fetch_add(&rcu_done, n, __ATOMIC_SEQ_CST);
    }
    return NULL;
}

/* Every callback queued so far has run. */
static void rcu_barrier(void)
{
    uint64_t want = __atomic_load_n(&rcu_queued, __ATOMIC_SEQ_CST);
    while (__atomic_load_n(&rcu_done, __ATOMIC_SEQ_CST) < want) {
        sched_yield();
    }
}

/* ---- what events.c needs ---- */
#define error_report(...) (fprintf(stderr, __VA_ARGS__), fputc('\n', stderr))
#include "panda/events-internal.h"
#include "ev_types.h"

static QemuMutex events_lock = PTHREAD_MUTEX_INITIALIZER;
static bool events_up = true;
static GMutex early_lock;
static struct rcu_head *early_frees;
static uint64_t sub_seq;

static void registry_init(void) {}
static void event_publish(PandaEvent *ev);
/* Every live subscription is ACTIVE (the capability and mode checks are not under test). */
static void event_eval(PandaEvent *ev)
{
    for (guint i = 0; i < ev->subs->len; i++) {
        ((PandaSub *)g_ptr_array_index(ev->subs, i))->state = PANDA_SUB_ACTIVE;
    }
    event_publish(ev);
}

#include "ev_fns.h"

/* ---- the test ---- */
static PandaEvent *ev;
static int window_mode;
static pthread_mutex_t win_lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t win_cond = PTHREAD_COND_INITIALIZER;
static int win_state;                   /* 1: open is in the window; 2: unsubscribed */
static uint64_t calls, opened, closed;

static void unit_inc_hook(void)
{
    if (!__atomic_load_n(&window_mode, __ATOMIC_ACQUIRE)) {
        return;
    }
    __atomic_store_n(&window_mode, 0, __ATOMIC_RELEASE);
    pthread_mutex_lock(&win_lock);
    win_state = 1;
    pthread_cond_broadcast(&win_cond);
    while (win_state != 2) {
        pthread_cond_wait(&win_cond, &win_lock);
    }
    pthread_mutex_unlock(&win_lock);
}

static void fn(void *ctx, void *args, void *data)
{
    (void)ctx; (void)args;
    __atomic_fetch_add(&calls, 1, __ATOMIC_RELAXED);
    if (data) {
        memset(data, 0x5a, 16);
    }
}

static PandaEvent *make_event(void)
{
    PandaEvent *e = g_new0(PandaEvent, 1);
    e->name = g_strdup("test_event");
    e->subs = g_ptr_array_new();
    e->declared = true;
    e->flags = PANDA_EVENT_INSTANCES;
    return e;
}

static void *unsubscriber(void *arg)
{
    panda_sub s = arg;

    rcu_register_thread();
    pthread_mutex_lock(&win_lock);
    while (win_state != 1) {
        pthread_cond_wait(&win_cond, &win_lock);
    }
    pthread_mutex_unlock(&win_lock);
    panda_unsubscribe(s);               /* live = false, refs 1 -> 0: the free is queued */
    pthread_mutex_lock(&win_lock);
    win_state = 2;
    pthread_cond_broadcast(&win_cond);
    pthread_mutex_unlock(&win_lock);
    return NULL;
}

static int window(void)
{
    pthread_t u;
    panda_event_instance inst;
    unsigned held;
    panda_sub s = panda_subscribe(NULL, ev, fn, NULL, ~0u, PANDA_SUB_OBSERVE);

    panda_sub_set_data_size(s, 16);
    pthread_create(&u, NULL, unsubscriber, s);
    __atomic_store_n(&window_mode, 1, __ATOMIC_RELEASE);
    rcu_read_lock();
    inst = panda_event_open(ev, NULL);  /* checks live, waits in the hook, then the ref */
    rcu_read_unlock();
    pthread_join(u, NULL);
    held = inst ? inst->n : 0;
    printf("window: the instance holds %u subscription(s) after the unsubscribe\n", held);
    rcu_barrier();                      /* time passes before the call returns */
    rcu_read_lock();
    panda_event_close(ev, inst, NULL);  /* reads the subscription again, drops the ref */
    rcu_read_unlock();
    rcu_barrier();
    printf("window: closed\n");
    if (held) {
        fprintf(stderr, "window: open took a reference to a subscription whose last one was "
                "dropped\n");
        return 1;
    }
    return 0;
}

static unsigned iters;

static void *vcpu(void *arg)
{
    (void)arg;
    rcu_register_thread();
    for (unsigned i = 0; i < iters; i++) {
        panda_event_instance inst;

        rcu_read_lock();
        inst = panda_event_open(ev, NULL);
        panda_event_emit(ev, NULL);
        rcu_read_unlock();
        if (inst) {
            __atomic_fetch_add(&opened, 1, __ATOMIC_RELAXED);
        }
        sched_yield();
        rcu_read_lock();
        if (inst) {
            panda_event_close(ev, inst, NULL);
            __atomic_fetch_add(&closed, 1, __ATOMIC_RELAXED);
        }
        rcu_read_unlock();
    }
    return NULL;
}

static int stress(unsigned nv)
{
    pthread_t t[32];
    unsigned subs = 0;
    int stop = 0;

    for (unsigned i = 0; i < nv; i++) {
        pthread_create(&t[i], NULL, vcpu, NULL);
    }
    while (!stop) {
        panda_sub s = panda_subscribe(NULL, ev, fn, NULL, ~0u, PANDA_SUB_OBSERVE);
        panda_sub_set_data_size(s, 16);
        sched_yield();
        panda_unsubscribe(s);
        subs++;
        stop = __atomic_load_n(&closed, __ATOMIC_RELAXED) + 64 >= (uint64_t)iters * nv / 2 &&
               subs > 1000;
        if (subs > 2000000) {
            break;
        }
    }
    for (unsigned i = 0; i < nv; i++) {
        pthread_join(t[i], NULL);
    }
    rcu_barrier();
    printf("stress: %u vCPUs, %u subscribe/unsubscribe, %" PRIu64 " instances opened, %" PRIu64
           " closed, %" PRIu64 " callbacks\n", nv, subs, opened, closed, calls);
    return opened == closed ? 0 : 1;
}

int main(int argc, char **argv)
{
    pthread_t rec;
    int rc;

    if (argc < 2) {
        fprintf(stderr, "usage: events_stress window | stress VCPUS ITERS\n");
        return 2;
    }
    rcu_register_thread();
    pthread_create(&rec, NULL, reclaimer, NULL);
    ev = make_event();
    if (!strcmp(argv[1], "window")) {
        rc = window();
    } else {
        iters = argc > 3 ? atoi(argv[3]) : 20000;
        rc = stress(argc > 2 ? atoi(argv[2]) : 4);
    }
    __atomic_store_n(&rcu_stop, 1, __ATOMIC_RELEASE);
    pthread_join(rec, NULL);
    return rc;
}
