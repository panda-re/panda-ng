/*
 * System-call injection sessions (include/panda/inject.h) for this target.
 *
 * Sessions wait in a queue until a vCPU reaches a user-mode instruction boundary of their target
 * (the CPU loop calls panda_inject_service() there while anything is queued or held:
 * PANDA_LOOP_INJECT). The thread's registers are saved, a token goes in its marker register, and
 * it enters the kernel as if it had executed a system call instruction just before the return
 * address (the current PC). Back in user mode
 * at that address with the token, the call's value goes to next(), which chooses the next call
 * or finishes; then the registers go back and the thread runs on.
 *
 * Only system calls the guest could have made itself; never a fault the guest would not take
 * (a session's next() may ask for one: PandaInjectStep.touch, a user access of the thread's own,
 * after its registers are back).
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */
#include "qemu/osdep.h"
#include "hw/core/boards.h"
#include "qemu/main-loop.h"
#include "qemu/timer.h"
#include "qemu/rcu.h"
#include "qapi/error.h"
#include "hw/core/cpu.h"
#include "exec/cpu-common.h"
#include "accel/tcg/cpu-ops.h"
#include "accel/tcg/cpu-mmu-index.h"
#include "accel/tcg/cpu-loop.h"
#include "accel/tcg/probe.h"
#include "system/tcg.h"
#include "system/replay.h"
#include "system/replay-analysis.h"
#include "panda/common.h"
#include "panda/hooks.h"
#include "panda/inject.h"
#include "panda/syscall-pair.h"
#include "plugins/qemu-plugin.h"
#include "inject-forks.h"
#if defined(TARGET_I386)
#include "target/i386/tcg/helper-tcg.h"
#endif
#if defined(TARGET_ARM)
#include "target/arm/internals.h"
#include "target/arm/syndrome.h"
#endif
#if defined(TARGET_MIPS)
#include "target/mips/internal.h"
#endif
#if defined(TARGET_PPC)
#include "target/ppc/internal.h"
#endif

__thread bool panda_inject_raising;

#include "inject-arch.h"

#define INJECT_TIMEOUT_NS (5 * NANOSECONDS_PER_SECOND)
/*
 * A thread still inside an injected call this long (guest time) after its session ended is taken
 * as gone (killed, exited, or left the call by a path that never comes back): its saved registers
 * are dropped (stats.leaked). PANDA_INJECT_ORPHAN_MS overrides it.
 */
#define INJECT_ORPHAN_NS (30 * NANOSECONDS_PER_SECOND)
/*
 * A recording that passed panda_inject_record_safe() starts or fails on the main loop, and
 * panda_inject_record_settled() says which. Only a recording started by QMP directly (not through
 * panda_record_begin()) has no such call when it fails: this host time lets sessions start again.
 */
#define INJECT_RECORD_PENDING_NS (30 * NANOSECONDS_PER_SECOND)

/* MIPS and LoongArch: ASIDs are allocated per CPU, so an ASID names no process across vCPUs */
#if defined(TARGET_MIPS) || defined(TARGET_LOONGARCH64)
#define INJ_ASID_PER_CPU 1
#endif

typedef struct Session Session;

/* A thread inside an injected call, or between two: its registers, to put back */
typedef struct Held {
    QTAILQ_ENTRY(Held) next;
    uint64_t asid;
    uint64_t sp;                /* the thread's own stack pointer (it goes back with the rest) */
    uint64_t csp;               /* the stack pointer while a call is out: sp, except on MIPS o32
                                 * (below sp, with arguments 5 and 6 at csp + 16) */
    uint64_t pc;                /* where the thread resumes */
    uint64_t ret_pc;            /* where the injected call returns */
    uint64_t token;             /* in the marker register while the call is out (0: none) */
    uint64_t tkey;              /* the thread's task key at the start, if has_tkey */
    bool has_tkey;
    unsigned len;               /* the call instruction's length: restart = ret_pc - len */
    int abi;
    uint32_t calls;             /* calls of this round that returned */
    int64_t orphaned;           /* QEMU_CLOCK_VIRTUAL when its session ended (0: it hasn't) */
    int64_t out;                /* QEMU_CLOCK_VIRTUAL when its current call went out */
    uint64_t seq;               /* creation order */
    int replace;                /* INJ_K_EXEC: an execve under REPLACE is out */
    uint64_t exec_seq;          /* then: held_seq and next_id when it went out */
    uint64_t exec_id;
    Session *s;                 /* NULL once the session is gone (timeout, cancel) */
    PandaInjectCall call;       /* the call out, for a restart */
    InjRegs regs;
} Held;

struct Session {
    QTAILQ_ENTRY(Session) next; /* the queue, then the list of completions to run */
    uint64_t id;
    int kind;
    uint64_t target;            /* asid or task key */
    int64_t deadline;           /* 0: none */
    int status;                 /* once finished */
    bool inflight;              /* a thread runs it now (in a call, or in next()) */
    bool busy;                  /* next() is running: nobody but its thread may finish it */
    bool cancelled;             /* end it at its thread's next boundary */
    bool timedout;              /* its deadline passed while next() ran */
    int refusal;                /* next() gave a call the engine refuses: its status */
    bool has_pending;           /* a call next() gave that could not go out yet */
    int pending_kind;           /* its INJ_K_* under REPLACE, or 0 */
    PandaInjectCall pending;
    uint32_t calls;
    /* panda_inject_hold: the thread is at the trap of its own call (hold_pc), with hold_sp */
    bool hold;
    bool hold_done;             /* its verdict was carried out at the thread's boundary */
    bool hold_has_key;
    int hold_verdict;           /* PANDA_INJECT_RESUME or _SKIP, from next()'s DONE */
    uint32_t hold_set;          /* RESUME: arguments to change */
    uint64_t hold_key, hold_asid, hold_sp, hold_pc, hold_ret_pc;
    int64_t hold_ret;
    uint64_t hold_args[6];
    PandaInjectCall hold_call;
    panda_inject_next_fn next_fn;
    panda_inject_done_fn done_fn;
    void *opaque;
};

/* Sessions finished under the lock, completed once it is dropped */
typedef QTAILQ_HEAD(, Session) DoneList;

static QemuMutex lock;
static bool inited;
static bool debug;              /* PANDA_INJECT_DEBUG: log each call and its answer */
static int64_t orphan_ns = INJECT_ORPHAN_NS;
static uint32_t token_seq, token_salt;
static QTAILQ_HEAD(, Session) sessions = QTAILQ_HEAD_INITIALIZER(sessions);
static QTAILQ_HEAD(, Held) held = QTAILQ_HEAD_INITIALIZER(held);
static unsigned nsessions, nheld;
static uint64_t next_id = 1;
static uint64_t held_seq;
static bool record_pending;     /* a recording passed its check and has not started or failed */
static int64_t record_pending_since;    /* QEMU_CLOCK_REALTIME */
static PandaInjectStats st;

/*
 * Threads let go after a hold (resuming their call): their entries at the trap are the held
 * call's own (PANDA_SYSCALL_RESUMED) until the thread is seen at its stack pointer elsewhere (the
 * call returned) or the orphan time passed. A restart of the call comes back to the trap at the
 * same stack pointer, and is the held call's too.
 */
#define INJECT_RESUMED_MAX 64
typedef struct Resumed {
    uint64_t asid, key, sp, pc;
    bool has_key;
    int64_t t;                  /* QEMU_CLOCK_VIRTUAL when it was let go */
} Resumed;
static Resumed resumed[INJECT_RESUMED_MAX];
static unsigned nresumed;
extern uint32_t panda_inject_resumed_n;    /* nresumed, read without the lock */
uint32_t panda_inject_resumed_take(CPUState *cpu, uint64_t pc);

/*
 * What a vCPU may pass by without the lock, published (RCU) whenever the lists change. A user-mode
 * boundary matters only in an address space in @v[0, nasid) or for a task key in
 * @v[nasid, nasid + nkey) (both sorted); with @all, every user-mode boundary does. Kernel-mode
 * boundaries never do: deadlines and orphan drops run from @due_timer.
 */
typedef struct Filt {
    struct rcu_head rcu;
    bool all;
    bool key_strict;            /* a user-mode boundary whose task key can't be read matters */
    unsigned nasid, nkey;
    uint64_t v[];
} Filt;
static Filt *filt;
static QEMUTimer *due_timer;
static int64_t due_armed = INT64_MAX;   /* QEMU_CLOCK_VIRTUAL: when @due_timer fires */

static void inject_init(void)
{
    if (!qatomic_read(&inited)) {
        static gsize once;
        if (g_once_init_enter(&once)) {
            const char *o = getenv("PANDA_INJECT_ORPHAN_MS");
            qemu_mutex_init(&lock);
            debug = getenv("PANDA_INJECT_DEBUG") != NULL;
            if (o && *o) {
                orphan_ns = (int64_t)g_ascii_strtoull(o, NULL, 10) * SCALE_MS;
            }
            token_salt = g_random_int();
            qatomic_set(&inited, true);
            g_once_init_leave(&once, 1);
        }
    }
}

#define DBG(...) do { if (debug) { fprintf(stderr, "inject: " __VA_ARGS__); } } while (0)

static int u64cmp(const void *a, const void *b)
{
    uint64_t x = *(const uint64_t *)a, y = *(const uint64_t *)b;

    return x < y ? -1 : x > y;
}

static bool in_set(const uint64_t *v, unsigned n, uint64_t x)
{
    while (n > 0) {
        unsigned m = n / 2;

        if (v[m] == x) {
            return true;
        }
        if (v[m] < x) {
            v += m + 1;
            n -= m + 1;
        } else {
            n = m;
        }
    }
    return false;
}

/* When a thread inside a call of @h's session is taken as gone (INT64_MAX: not yet known) */
static int64_t held_drop_at(Held *h)
{
    if (h->s && h->s->busy) {
        return INT64_MAX;       /* next() is running for it: it is back */
    }
    if (h->orphaned) {
        return h->orphaned + orphan_ns;
    }
    if (h->s && !h->s->deadline && h->out) {
        return h->out + orphan_ns;  /* a session without a deadline: from when the call went out */
    }
    return INT64_MAX;
}

static void due_cb(void *opaque);

/* lock held: publish what a vCPU may pass by, and arm the timer for the next deadline */
static void filt_update(void)
{
    Filt *f, *old = filt;
    uint64_t *a, *k;
    unsigned na = 0, nk = 0;
    int64_t due = INT64_MAX;
    bool all = record_pending, strict = false;
    Session *s;
    Held *h;

    a = g_new(uint64_t, nsessions + nheld + nresumed + 1);
    k = g_new(uint64_t, nsessions + 2 * nheld + nresumed + 1);
    QTAILQ_FOREACH(s, &sessions, next) {
        /* (one whose next() is running when its deadline passes ends when next() returns) */
        if (s->deadline && s->deadline < due && !(s->busy && s->cancelled)) {
            due = s->deadline;
        }
        if (s->inflight || s->cancelled) {
            continue;
        }
        if (s->kind == PANDA_INJECT_TARGET_ASID) {
            a[na++] = s->target;
        } else {
            k[nk++] = s->target;
        }
    }
    QTAILQ_FOREACH(h, &held, next) {
        int64_t t = held_drop_at(h);

        if (t < due) {
            due = t;
        }
        if (h->has_tkey && h->replace == INJ_K_EXEC) {
            k[nk++] = h->tkey;      /* its new image, in another address space */
        }
#ifdef INJ_ASID_PER_CPU
        /* the token is matched on any vCPU: by the thread's task key, or everywhere */
        if (h->has_tkey) {
            k[nk++] = h->tkey;
            strict = true;
        } else {
            all = true;
        }
#else
        a[na++] = h->asid;
#endif
    }
    for (unsigned i = 0; i < nresumed; i++) {
        Resumed *m = &resumed[i];

        if (m->t + orphan_ns < due) {
            due = m->t + orphan_ns;
        }
        if (m->has_key) {
            k[nk++] = m->key;
        } else {
#ifdef INJ_ASID_PER_CPU
            all = true;
#else
            a[na++] = m->asid;
#endif
        }
    }
    qsort(a, na, sizeof(*a), u64cmp);
    qsort(k, nk, sizeof(*k), u64cmp);
    if (!old || old->all != all || old->key_strict != strict || old->nasid != na ||
        old->nkey != nk || memcmp(old->v, a, na * sizeof(*a)) ||
        memcmp(old->v + na, k, nk * sizeof(*k))) {
        f = g_malloc(sizeof(*f) + (na + nk) * sizeof(uint64_t));
        f->all = all;
        f->key_strict = strict;
        f->nasid = na;
        f->nkey = nk;
        memcpy(f->v, a, na * sizeof(*a));
        memcpy(f->v + na, k, nk * sizeof(*k));
        qatomic_rcu_set(&filt, f);
        if (old) {
            g_free_rcu(old, rcu);
        }
    }
    g_free(a);
    g_free(k);
    /* armed only earlier, never later: a timer that fires early (or for nothing) arms again */
    if (due < due_armed) {
        due_armed = due;
        if (!due_timer) {
            due_timer = timer_new_ns(QEMU_CLOCK_VIRTUAL, due_cb, NULL);
        }
        timer_mod(due_timer, due + 1);
    }
}

/* lock held: what the CPU loop has to look at */
static void update_loop_bit(void)
{
    filt_update();
    if (QTAILQ_EMPTY(&sessions) && QTAILQ_EMPTY(&held) && !nresumed) {
        qatomic_and(&panda_loop_hooks, ~PANDA_LOOP_INJECT);
    } else {
        qatomic_or(&panda_loop_hooks, PANDA_LOOP_INJECT);
    }
}

/* lock held: @s's thread makes its held call now (a held entry's verdict RESUME) */
static void resumed_add(Session *s)
{
    if (nresumed == INJECT_RESUMED_MAX) {
        memmove(&resumed[0], &resumed[1], sizeof(resumed[0]) * (INJECT_RESUMED_MAX - 1));
        nresumed--;
    }
    resumed[nresumed++] = (Resumed) {
        .asid = s->hold_asid, .key = s->hold_key, .has_key = s->hold_has_key,
        .sp = s->hold_sp, .pc = s->hold_pc, .t = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL),
    };
    qatomic_set(&panda_inject_resumed_n, nresumed);
}

static void resumed_del(unsigned i)
{
    memmove(&resumed[i], &resumed[i + 1], sizeof(resumed[0]) * (nresumed - i - 1));
    nresumed--;
    qatomic_set(&panda_inject_resumed_n, nresumed);
}

static bool task_key(CPUState *cs, uint64_t *key);

/* lock held: is the thread at this boundary @m's? */
static bool resumed_is(CPUState *cs, Resumed *m, uint64_t asid, uint64_t sp, int *keyed,
                       uint64_t *key)
{
    if (m->sp != sp) {
        return false;
    }
    if (m->has_key) {
        if (*keyed < 0) {
            *keyed = task_key(cs, key);
        }
        return *keyed && *key == m->key;
    }
    return m->asid == asid;
}

/* lock held: take a session off the queue, to complete once the lock is dropped */
static void finish(Session *s, int status, DoneList *d)
{
    Held *h;

    QTAILQ_REMOVE(&sessions, s, next);
    nsessions--;
    if (s->hold && !s->hold_done && status != PANDA_INJECT_EXITED &&
        status != PANDA_INJECT_EXECED) {
        s->hold_done = true;
        resumed_add(s);         /* its thread makes the call as it was, whenever it runs */
    }
    QTAILQ_FOREACH(h, &held, next) {
        if (h->s == s) {
            h->s = NULL;        /* the registers still go back when the thread does */
            h->orphaned = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) | 1;
        }
    }
    s->inflight = false;
    s->status = status;
    st.completed++;
    QTAILQ_INSERT_TAIL(d, s, next);
}

static void complete(DoneList *d)
{
    Session *s;

    while ((s = QTAILQ_FIRST(d))) {
        QTAILQ_REMOVE(d, s, next);
        DBG("session %" PRIu64 " done: %s\n", s->id, panda_inject_strerror(s->status));
        if (s->done_fn) {
            s->done_fn(s->opaque, s->id, s->status);
        }
        g_free(s);
    }
}

/*
 * Lock held: sessions past their deadline end (a thread inside one of their calls gets its
 * registers back when it returns), unless next() is running; threads that never came back from a
 * call are dropped.
 */
static void sweep(int64_t now, DoneList *d)
{
    Session *s, *sn;
    Held *h, *hn;

    for (unsigned k = 0; k < nresumed;) {
        if (now > resumed[k].t + orphan_ns) {
            resumed_del(k);
        } else {
            k++;
        }
    }

    QTAILQ_FOREACH_SAFE(s, &sessions, next, sn) {
        if (s->deadline && now > s->deadline) {
            if (!s->busy) {
                finish(s, s->cancelled ? PANDA_INJECT_ECANCELED : PANDA_INJECT_ETIMEDOUT, d);
            } else if (!s->cancelled) {
                s->cancelled = s->timedout = true;
            }
        }
    }
    QTAILQ_FOREACH_SAFE(h, &held, next, hn) {
        if (now > held_drop_at(h)) {
            DBG("asid %#" PRIx64 ": a thread never came back to %#" PRIx64 ": dropped\n",
                h->asid, h->ret_pc);
            QTAILQ_REMOVE(&held, h, next);
            nheld--;
            st.leaked++;
            if (h->s) {
                finish(h->s, PANDA_INJECT_EABANDONED, d);   /* a session without a deadline */
            }
            g_free(h);
        }
    }
}

static void due_cb(void *opaque)
{
    DoneList d = QTAILQ_HEAD_INITIALIZER(d);

    qemu_mutex_lock(&lock);
    due_armed = INT64_MAX;
    sweep(qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL), &d);
    update_loop_bit();
    qemu_mutex_unlock(&lock);
    complete(&d);
}

const char *panda_inject_strerror(int status)
{
    switch (status) {
    case PANDA_INJECT_OK: return "ok";
    case PANDA_INJECT_QUEUED: return "queued";
    case PANDA_INJECT_EXITED: return "replaced: the thread exited (exit or exit_group)";
    case PANDA_INJECT_EXECED: return "replaced: execve succeeded; the thread runs a new image";
    case PANDA_INJECT_ETIMEDOUT: return "the target did not run in user mode in time";
    case PANDA_INJECT_ECANCELED: return "cancelled (or a snapshot load or reset came first)";
    case PANDA_INJECT_ERECORD:
        return "refused: record/replay is active or starting (a recording can't hold injected calls)";
    case PANDA_INJECT_EACCEL: return "refused: not supported under this accelerator";
    case PANDA_INJECT_EARCH: return "refused: no system-call injector for this target or task";
    case PANDA_INJECT_EINVAL:
        return "refused: bad target (an address-space target on a MIPS machine with several "
               "CPUs: use a task target), no next(), or a replacement by a call that returns";
    case PANDA_INJECT_EBUSY: return "refused: too many sessions outstanding";
    case PANDA_INJECT_EABANDONED:
        return "the thread left the call by another path (longjmp, rseq abort)";
    case PANDA_INJECT_EFAILED: return "next() gave up";
    case PANDA_INJECT_ENOTHERE:
        return "refused: not in a system-call entry callback, or at an entry that can't be held";
    case PANDA_INJECT_ERESUMED: return "refused: the entry is a held call made after its hold";
    case PANDA_INJECT_EFORK:
        return "refused: fork, vfork, clone, clone3 or MIPS o32 syscall (they return twice)";
    case PANDA_INJECT_ENORETURN:
        return "refused: exit, exit_group, execve, execveat, sigreturn or rt_sigreturn (they don't "
               "return to the call; all but the sigreturns are allowed as a replacement)";
    }
    return "unknown";
}

void panda_inject_stats(PandaInjectStats *out)
{
    inject_init();
    qemu_mutex_lock(&lock);
    *out = st;
    out->held = nheld;
    out->queued = nsessions;
    qemu_mutex_unlock(&lock);
}

bool panda_inject_record_safe(Error **errp)
{
    Session *s;
    unsigned running = 0, choosing = 0;

    if (!qatomic_read(&inited)) {
        return true;
    }
    qemu_mutex_lock(&lock);
    QTAILQ_FOREACH(s, &sessions, next) {
        running += s->inflight;
        choosing += s->busy;
    }
    if (nheld || running) {
        qemu_mutex_unlock(&lock);
        error_setg(errp, "injection sessions are running: %u thread(s) inside an injected system "
                   "call, %u session(s) choosing a call (try again: registers go back when a "
                   "call returns, and a thread that never comes back is dropped %" PRId64
                   " s after its session ended)", nheld, choosing,
                   (int64_t)(orphan_ns / NANOSECONDS_PER_SECOND));
        return false;
    }
    /* nothing starts until the recording has started or failed (panda_inject_record_settled) */
    record_pending = true;
    record_pending_since = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
    update_loop_bit();
    qemu_mutex_unlock(&lock);
    return true;
}

void panda_inject_record_settled(void)
{
    if (!qatomic_read(&inited)) {
        return;
    }
    qemu_mutex_lock(&lock);
    record_pending = false;
    update_loop_bit();
    qemu_mutex_unlock(&lock);
}

/* lock held */
static bool may_start(void)
{
    if (!replay_analysis_write_allowed()) {
        return false;
    }
    if (record_pending) {
        if (qemu_clock_get_ns(QEMU_CLOCK_REALTIME) - record_pending_since <
            INJECT_RECORD_PENDING_NS) {
            return false;
        }
        record_pending = false;
    }
    return true;
}

#ifdef INJ_ASID_PER_CPU
static bool smp_many(void)
{
    return current_machine && current_machine->smp.max_cpus > 1;
}
#endif

static int submit_common(Session *s, uint64_t timeout_ns, uint64_t *id)
{
    if (!s->next_fn) {
        g_free(s);
        return PANDA_INJECT_EINVAL;
    }
    if (!replay_analysis_write_allowed()) {
        g_free(s);
        return PANDA_INJECT_ERECORD;    /* the calls would not be in the recording */
    }
    if (!tcg_enabled()) {
        g_free(s);
        return PANDA_INJECT_EACCEL;
    }
#ifdef INJ_NO_INJECTOR
    g_free(s);
    return PANDA_INJECT_EARCH;
#else
#if defined(TARGET_MIPS)
    /* MIPS ASIDs are per CPU: the same number is another process on another vCPU */
    if (s->kind == PANDA_INJECT_TARGET_ASID && smp_many()) {
        g_free(s);
        return PANDA_INJECT_EINVAL;
    }
#endif
    if (timeout_ns != UINT64_MAX) {
        s->deadline = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) +
                      (timeout_ns ? timeout_ns : INJECT_TIMEOUT_NS);
    }
    qemu_mutex_lock(&lock);
    if (nsessions >= PANDA_INJECT_MAX_OUTSTANDING) {
        qemu_mutex_unlock(&lock);
        g_free(s);
        return PANDA_INJECT_EBUSY;
    }
    s->id = next_id++;
    if (id) {
        *id = s->id;
    }
    QTAILQ_INSERT_TAIL(&sessions, s, next);
    nsessions++;
    st.submitted++;
    update_loop_bit();
    qemu_mutex_unlock(&lock);
    return PANDA_INJECT_QUEUED;
#endif
}

/*
 * The vCPUs that may be running the target of a session just queued back to their loop, where
 * it is looked at: for an address-space target, those in it (any other reaches its loop on its
 * way there); for a task, all.
 */
static void kick(int kind, uint64_t target)
{
    CPUState *cs;

    WITH_RCU_READ_LOCK_GUARD() {
        CPU_FOREACH(cs) {
#ifndef INJ_ASID_PER_CPU
            if (kind == PANDA_INJECT_TARGET_ASID && panda_current_asid(cs) != target) {
                continue;
            }
#endif
            cpu_exit(cs);
        }
    }
}

int panda_inject_submit(int kind, uint64_t target, uint64_t timeout_ns,
                        panda_inject_next_fn next, panda_inject_done_fn done, void *opaque,
                        uint64_t *id)
{
    Session *s;
    int r;

    inject_init();
    if (kind != PANDA_INJECT_TARGET_ASID && kind != PANDA_INJECT_TARGET_TASK) {
        return PANDA_INJECT_EINVAL;
    }
    s = g_new0(Session, 1);
    s->kind = kind;
    s->target = target;
    s->next_fn = next;
    s->done_fn = done;
    s->opaque = opaque;
    r = submit_common(s, timeout_ns, id);
    if (r == PANDA_INJECT_QUEUED) {
        kick(kind, target);
    }
    return r;
}

bool panda_inject_cancel(uint64_t id)
{
    DoneList d = QTAILQ_HEAD_INITIALIZER(d);
    Session *s;

    if (!qatomic_read(&inited)) {
        return false;
    }
    qemu_mutex_lock(&lock);
    QTAILQ_FOREACH(s, &sessions, next) {
        if (s->id == id) {
            break;
        }
    }
    if (s && !s->cancelled) {
        s->cancelled = true;
        if (!s->inflight) {
            finish(s, PANDA_INJECT_ECANCELED, &d);
        } else if (!s->busy) {
            /*
             * A thread is inside one of its calls: the session ends when the thread is back and
             * its registers are, or at its deadline if the thread doesn't come back by then (a
             * session without one gets the orphan time).
             */
            if (!s->deadline) {
                s->deadline = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) + orphan_ns;
            }
        }
        /* else: next() is running; its thread ends it when next() returns */
    } else {
        s = NULL;
    }
    update_loop_bit();
    qemu_mutex_unlock(&lock);
    complete(&d);
    return s != NULL;
}

bool panda_inject_can_wait(void)
{
    return current_cpu == NULL && !bql_locked();
}

int panda_inject_abi(CPUState *cpu)
{
#ifdef INJ_NO_INJECTOR
    return -1;
#else
    uint64_t sp;
    int abi;
    return cpu && inj_user(cpu, &sp, &abi) == 1 ? abi : -1;
#endif
}

#ifndef INJ_NO_INJECTOR

/* --- The service ---------------------------------------------------------------------- */

static uint64_t new_token(void)
{
    /* below 2^31 and not 0: the same in a 32-bit register and sign-extended on MIPS64 */
    return 0x40000000u | ((++token_seq * 0x9e3779b1u ^ token_salt) & 0x3fffffffu);
}

static bool user_write(uint64_t addr, const void *buf, size_t len)
{
    GByteArray *b = g_byte_array_new();
    int ret;

    g_byte_array_append(b, buf, len);
    ret = qemu_plugin_write_memory_vaddr_fault(addr, b, QEMU_PLUGIN_VADDR_USER, false);
    g_byte_array_unref(b);
    return ret == QEMU_PLUGIN_VADDR_OK;
}

/*
 * MIPS o32 takes arguments 5 and 6 from the caller's argument area, 16 and 20 bytes above sp. The
 * thread's own frame is not ours to write: while a call is out its sp is csp, 32 bytes below its
 * own (the space below sp is free in o32: no red zone), and the arguments go at csp + 16.
 */
static uint64_t call_sp(int abi, uint64_t sp)
{
    return abi == PANDA_INJECT_ABI_MIPS_O32 ? (sp - 32) & ~(uint64_t)7 : sp;
}

/* Before injecting @c from @h: MIPS o32's arguments 5 and 6. False if that needs a fault first:
 * *touch is the address for the thread to write to. */
static bool stack_put(Held *h, const PandaInjectCall *c, uint64_t *touch)
{
    uint8_t w[8];

    if (h->abi != PANDA_INJECT_ABI_MIPS_O32 || (c->nargs >= 0 && c->nargs <= 4)) {
        return true;
    }
#if TARGET_BIG_ENDIAN
    stl_be_p(w, c->args[4]);
    stl_be_p(w + 4, c->args[5]);
#else
    stl_le_p(w, c->args[4]);
    stl_le_p(w + 4, c->args[5]);
#endif
    if (!user_write(h->csp + 16, w, 8)) {
        *touch = h->csp + 16;
        return false;
    }
    return true;
}

/*
 * A user-mode access of the thread's own at this boundary, which may fault (a page the guest's
 * kernel refills in software, or populated by a call that just succeeded): the kernel resolves
 * it and returns to this instruction. Returns only if no fault was needed.
 */
static void touch_page(CPUState *cs, uint64_t addr, bool write)
{
    DBG("vcpu %d touch %#" PRIx64 " %s at %#" PRIx64 "\n", cs->cpu_index, addr,
        write ? "write" : "read", inj_get_pc(cs));
    if (!cs->cc->tcg_ops->user_mmu_index) {
        return;
    }
    probe_access(cpu_env(cs), addr, 1, write ? MMU_DATA_STORE : MMU_DATA_LOAD,
                 cs->cc->tcg_ops->user_mmu_index(cs), 0);
}

static bool task_key(CPUState *cs, uint64_t *key)
{
    switch (panda_task_key(cs, key)) {
    case PANDA_TASK_KEY_REG:
    case PANDA_TASK_KEY_WORD:
        return true;
    }
    return false;
}

/* lock held: does @s target the thread at this boundary? The task key is read once (@keyed) */
static bool session_matches(CPUState *cs, Session *s, uint64_t asid, int64_t now, int *keyed,
                            uint64_t *key, uint64_t sp, uint64_t pc)
{
    if (s->inflight || s->cancelled || (s->deadline && now > s->deadline)) {
        return false;
    }
    if (s->hold && (pc != s->hold_pc || sp != s->hold_sp)) {
        return false;           /* a held thread: at its trap, with its stack pointer */
    }
    if (s->kind == PANDA_INJECT_TARGET_ASID) {
        return s->target == asid;
    }
    if (*keyed < 0) {
        *keyed = task_key(cs, key);
    }
    return *keyed && *key == s->target;
}

/* Inject @h's call. Drops the lock; does not return. */
static G_NORETURN void go(CPUState *cs, Held *h, DoneList *d)
{
    /*
     * The token goes out with each call whose arguments leave the marker register free (on i386
     * a six-argument call takes ebp); otherwise this call's return is recognized by its stack
     * pointer and return address alone.
     */
    if (!inj_marker_ok(h->abi, h->call.nargs)) {
        h->token = 0;
    } else if (!h->token) {
        h->token = new_token();
    }
    if (h->token) {
        inj_marker_set(cs, h->abi, h->token);
    }
    h->out = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);
#if defined(TARGET_MIPS)
    cpu_env(cs)->active_tc.gpr[29] = h->csp;
#endif
    DBG("vcpu %d asid %#" PRIx64 " session %" PRIu64 " call %" PRId64 " (%#" PRIx64 ", %#"
        PRIx64 ", %#" PRIx64 ", ...) returning to %#" PRIx64 " sp %#" PRIx64 "\n", cs->cpu_index,
        h->asid, h->s ? h->s->id : 0, h->call.nr, h->call.args[0], h->call.args[1],
        h->call.args[2], h->ret_pc, h->csp);
    update_loop_bit();
    qemu_mutex_unlock(&lock);
    complete(d);
    inj_enter(cs, h->abi, h->ret_pc, &h->call);
}

/* What next() answered, with the call it gave */
typedef struct Answer {
    int r;
    int kind;                   /* REPLACE: INJ_K_EXIT, INJ_K_EXIT_GROUP or INJ_K_EXEC */
    PandaInjectCall c;
    uint64_t touch;
    bool touch_write;
} Answer;

/*
 * The session's next call: one that could not go out before, or next()'s answer (called without
 * the lock; @s is inflight and busy meanwhile, so nobody else finishes it).
 */
static void ask(CPUState *cs, Session *s, int abi, uint32_t calls, int64_t ret, Answer *a)
{
    PandaInjectStep step = {
        .id = s->id, .abi = abi, .calls = calls, .ret = ret, .touch = (uint64_t)-1,
        .held = s->hold, .call = s->hold_call,
    };
    int why;

    a->touch = (uint64_t)-1;
    a->touch_write = false;
    a->kind = 0;
    if (s->has_pending) {
        s->has_pending = false;
        a->r = s->pending_kind ? PANDA_INJECT_REPLACE : PANDA_INJECT_CALL;
        a->kind = s->pending_kind;
        a->c = s->pending;
    } else {
        a->c = (PandaInjectCall) { .nargs = -1 };
        s->busy = true;
        qemu_mutex_unlock(&lock);
        a->r = s->next_fn(s->opaque, cs, &step, &a->c);
        qemu_mutex_lock(&lock);
        s->busy = false;
        a->touch = step.touch;
        a->touch_write = step.touch_write;
        if (a->r < PANDA_INJECT_DONE || a->r > PANDA_INJECT_REPLACE) {
            a->r = PANDA_INJECT_FAIL;
        }
        if (s->hold && a->r == PANDA_INJECT_DONE) {
            s->hold_verdict = step.verdict == PANDA_INJECT_SKIP ? PANDA_INJECT_SKIP
                                                                : PANDA_INJECT_RESUME;
            s->hold_ret = step.ret_value;
            s->hold_set = step.set_args & 0x3f;
            memcpy(s->hold_args, step.args, sizeof(s->hold_args));
        }
    }
    if (s->cancelled && (a->r == PANDA_INJECT_CALL || a->r == PANDA_INJECT_REPLACE)) {
        a->r = PANDA_INJECT_DONE;
    }
    why = 0;
    if (a->r == PANDA_INJECT_CALL) {
        why = inj_call_refused(abi, a->c.nr);
    } else if (a->r == PANDA_INJECT_REPLACE && !a->kind) {
        uint64_t key;

        why = inj_call_replace(abi, a->c.nr);
        if (why == INJ_K_EXEC && !task_key(cs, &key)) {
            why = PANDA_INJECT_EARCH;   /* the new image could not be told apart */
        }
        if (why > 0) {
            a->kind = why;
            why = 0;
        }
    }
    if (why) {
        DBG("session %" PRIu64 " refused call %" PRId64 ": %s\n", s->id, a->c.nr,
            panda_inject_strerror(why));
        s->refusal = why;
        a->r = PANDA_INJECT_FAIL;
    }
}

/* Lock held: give up the calls an image's end leaves without a thread: sessions queued (not
 * running) for address space @asid before session @id_mark; with @seq_mark, threads of @asid
 * held up to @seq_mark (an execve kills them before it succeeds) */
static void drop_image(uint64_t asid, uint64_t id_mark, uint64_t seq_mark, DoneList *d)
{
#ifndef INJ_ASID_PER_CPU
    Session *s, *sn;
    Held *h, *hn;

    QTAILQ_FOREACH_SAFE(h, &held, next, hn) {
        if (h->asid == asid && h->seq <= seq_mark) {
            QTAILQ_REMOVE(&held, h, next);
            nheld--;
            st.leaked++;
            if (h->s) {
                finish(h->s, PANDA_INJECT_EABANDONED, d);
            }
            g_free(h);
        }
    }
    QTAILQ_FOREACH_SAFE(s, &sessions, next, sn) {
        if (!s->inflight && s->kind == PANDA_INJECT_TARGET_ASID && s->target == asid &&
            s->id < id_mark) {
            finish(s, PANDA_INJECT_ECANCELED, d);
        }
    }
#endif
}

/*
 * Inject @h's exit or exit_group (REPLACE): the thread does not come back. Its registers are
 * dropped and its session ends EXITED now. @h is not in the held list. Drops the lock; does not
 * return.
 */
static G_NORETURN void go_exit(CPUState *cs, Held *h, int kind, DoneList *d)
{
    PandaInjectCall c = h->call;
    int abi = h->abi;
    uint64_t ret_pc = h->ret_pc;

    st.replaced++;
    if (kind == INJ_K_EXIT_GROUP) {
        drop_image(h->asid, next_id, 0, d);
    }
    if (h->s) {
        finish(h->s, PANDA_INJECT_EXITED, d);
    }
#if defined(TARGET_MIPS)
    cpu_env(cs)->active_tc.gpr[29] = h->csp;
#endif
    DBG("vcpu %d asid %#" PRIx64 " replaced by %s %" PRId64 "\n", cs->cpu_index, h->asid,
        kind == INJ_K_EXIT ? "exit" : "exit_group", c.nr);
    g_free(h);
    update_loop_bit();
    qemu_mutex_unlock(&lock);
    complete(d);
    inj_enter(cs, abi, ret_pc, &c);
}

/* Lock held: @h's execve (REPLACE) went out: mark it */
static void exec_out(CPUState *cs, Held *h)
{
    h->replace = INJ_K_EXEC;
    h->has_tkey = task_key(cs, &h->tkey);
    h->exec_seq = held_seq;
    h->exec_id = next_id;
}

/* Lock held: @x's thread is in its new image (its execve under REPLACE succeeded) */
static void execed(Held *x, DoneList *d)
{
    QTAILQ_REMOVE(&held, x, next);
    nheld--;
    st.replaced++;
    drop_image(x->asid, x->exec_id, x->exec_seq, d);
    if (x->s) {
        finish(x->s, PANDA_INJECT_EXECED, d);
    }
    g_free(x);
}

/*
 * Lock held: a held session's thread, its registers back, leaves the session at its trap with
 * next()'s final answer @r: the verdict. SKIP: past the trap with the value; otherwise the task
 * makes its call (arguments changed, after a DONE that changed them).
 */
static void hold_end(CPUState *cs, Session *s, int r, int abi)
{
    bool ok = r == PANDA_INJECT_DONE && !s->cancelled;

    s->hold_done = true;
    if (ok && s->hold_verdict == PANDA_INJECT_SKIP) {
        DBG("vcpu %d session %" PRIu64 " skips call %" PRId64 ": %" PRId64 "\n", cs->cpu_index,
            s->id, s->hold_call.nr, s->hold_ret);
        inj_set_ret(cs, abi, s->hold_ret);
        inj_set_pc(cs, s->hold_ret_pc);
        st.skipped++;
        return;
    }
    if (ok && s->hold_set) {
        PandaInjectCall c = s->hold_call;
        int n = 0;

        for (int i = 0; i < 6; i++) {
            if (s->hold_set & (1u << i)) {
                c.args[i] = s->hold_args[i];
                n = i + 1;
            }
        }
        c.nargs = n;
#if defined(TARGET_MIPS)
        if (abi == PANDA_INJECT_ABI_MIPS_O32) {
            for (int i = 4; i < n; i++) {
                uint32_t w = c.args[i];

                if (s->hold_set & (1u << i)) {
                    user_write(s->hold_sp + 16 + 4 * (i - 4), &w, 4);
                }
            }
        }
#endif
        inj_set_call(cs, abi, &c);
    }
    resumed_add(s);
}

/* lock held: the session's state after its thread let go of it, with next()'s answer @r */
static void settle(Session *s, int r, bool rec, DoneList *d)
{
    s->inflight = false;
    if (rec) {
        finish(s, PANDA_INJECT_ERECORD, d);
    } else if (s->cancelled) {
        finish(s, s->timedout ? PANDA_INJECT_ETIMEDOUT : PANDA_INJECT_ECANCELED, d);
    } else if (r == PANDA_INJECT_DONE) {
        finish(s, PANDA_INJECT_OK, d);
    } else if (r == PANDA_INJECT_FAIL) {
        finish(s, s->refusal ? s->refusal : PANDA_INJECT_EFAILED, d);
    }
    /* AGAIN: it stays queued */
}

/* Lock held: @h's thread leaves the session: its registers go back (the PC too, if @pc) */
static void release(CPUState *cs, Held *h, bool pc)
{
    inj_restore(cs, &h->regs);
    if (pc) {
        inj_set_pc(cs, h->pc);
    }
    QTAILQ_REMOVE(&held, h, next);
    nheld--;
}

/* Unlock, complete, take the thread's own access at @touch if any, and look the block up again */
static G_NORETURN void leave(CPUState *cs, DoneList *d, uint64_t touch, bool write)
{
    update_loop_bit();
    qemu_mutex_unlock(&lock);
    complete(d);
    if (touch != (uint64_t)-1) {
        touch_page(cs, touch, write);
    }
    cpu_loop_exit_noexc(cs);
}

static void warn_rec(void)
{
    static bool said;
    if (!said) {
        said = true;
        fprintf(stderr, "panda: inject: a thread came back from an injected system call during "
                "record/replay: its registers go back, which the recording does not hold\n");
    }
}

/* A thread back at the return address (or restart point) of @h's call, with its token */
static G_NORETURN void back(CPUState *cs, Held *h, uint64_t pc, bool rec, DoneList *d)
{
    Session *s = h->s;
    bool live = s && !s->cancelled && !rec;
    Answer a = { .r = PANDA_INJECT_DONE, .touch = (uint64_t)-1 };

    if (pc == h->ret_pc - h->len) {
        /* the kernel restarts the call (its return address minus the instruction): again,
         * unless the session is over */
        if (live) {
            st.restarts++;
            go(cs, h, d);
        }
    } else if (live) {
        int64_t ret = inj_retval(cs, h->abi);

        h->replace = 0;         /* an execve that returned failed: an ordinary call */
        s->calls++;
        h->calls++;
        ask(cs, s, h->abi, h->calls, ret, &a);
        if (a.r == PANDA_INJECT_CALL || a.r == PANDA_INJECT_REPLACE) {
            uint64_t touch = (uint64_t)-1;

            h->call = a.c;
            if (stack_put(h, &a.c, &touch)) {
                st.calls++;
                if (a.kind == INJ_K_EXIT || a.kind == INJ_K_EXIT_GROUP) {
                    QTAILQ_REMOVE(&held, h, next);
                    nheld--;
                    go_exit(cs, h, a.kind, d);
                }
                if (a.kind == INJ_K_EXEC) {
                    exec_out(cs, h);
                }
                go(cs, h, d);
            }
            /* the stack arguments are a fault away: end this part, the call waits */
            s->has_pending = true;
            s->pending_kind = a.kind;
            s->pending = a.c;
            a.r = PANDA_INJECT_AGAIN;
            a.touch = touch;
            a.touch_write = true;
        }
    }
    if (rec) {
        warn_rec();
    }
    release(cs, h, true);
    if (s && s->hold && a.r != PANDA_INJECT_AGAIN) {
        hold_end(cs, s, a.r, h->abi);
    }
    if (s) {
        settle(s, a.r, rec || !replay_analysis_write_allowed(), d);
    }
    g_free(h);
    leave(cs, d, a.touch, a.touch_write);
}

void panda_inject_service(CPUState *cs)
{
    DoneList d = QTAILQ_HEAD_INITIALIZER(d);
    uint64_t sp = 0, asid, pc, touch = (uint64_t)-1, key = 0;
    int user, abi = -1, keyed = -1;
    int64_t now;
    bool rec;
    Session *s, *sn;
    Held *h, *hn;
    Answer a;

    if (cs->cflags_next_tb != -1) {
        return;     /* a one-off block (CF_NOIRQ, CF_LAST_IO) comes first */
    }
    inject_init();
    user = inj_user(cs, &sp, &abi);
    if (replay_analysis_write_allowed()) {
        bool pass = true;

        /*
         * Without the lock: nothing happens in kernel mode, nor in an address space or task that
         * no session targets and no thread inside a call is in.
         */
        if (user == 0) {
            return;
        }
        asid = panda_current_asid(cs);
        WITH_RCU_READ_LOCK_GUARD() {
            Filt *f = qatomic_rcu_read(&filt);

            if (!f || f->all || in_set(f->v, f->nasid, asid)) {
                pass = false;
            } else if (f->nkey) {
                keyed = task_key(cs, &key);
                pass = keyed ? !in_set(f->v + f->nasid, f->nkey, key) : !f->key_strict;
            }
        }
        if (pass) {
            return;
        }
    }
    now = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);
    qemu_mutex_lock(&lock);

    /*
     * A recording or replay started after these were queued: serving them now would put system
     * calls in the recording that its replay never makes. Refuse them. A thread inside an
     * injected call can't be here (starting a recording is refused while one is, or while a
     * session is choosing a call); if one is anyway, it still gets its registers back.
     */
    rec = !replay_analysis_write_allowed();
    if (rec) {
        record_pending = false;
        QTAILQ_FOREACH_SAFE(s, &sessions, next, sn) {
            if (!s->inflight) {
                finish(s, PANDA_INJECT_ERECORD, &d);
            }
        }
    }

    if (user == 0) {
        goto out;
    }
    asid = panda_current_asid(cs);
    pc = inj_get_pc(cs);

    /*
     * A thread back from an injected call: it carries the call's token in the marker register
     * (the address space must match too, where an ASID is the same on every vCPU), or, for a
     * call without a token, it is at the call's stack pointer and return address in the same
     * address space.
     */
    h = NULL;
    if (user > 0) {
        QTAILQ_FOREACH(hn, &held, next) {
            if (hn->abi != abi) {
                continue;
            }
            if (hn->token) {
                if (inj_marker_get(cs, abi) != hn->token) {
                    continue;
                }
#ifndef INJ_ASID_PER_CPU
                if (hn->asid != asid) {
                    continue;
                }
#endif
            } else if (hn->asid != asid || hn->csp != sp ||
                       (pc != hn->ret_pc && pc != hn->ret_pc - hn->len)) {
                continue;
            }
            h = hn;
            break;
        }
    }
    if (h) {
        if (sp != h->csp) {
            /* a signal handler over the call (its frame is below the call's) */
            st.overframes++;
            goto out;
        }
        if (pc != h->ret_pc && pc != h->ret_pc - h->len) {
            /*
             * At the call's stack pointer with the token, elsewhere: the kernel sent the thread
             * to another PC on its way out (an rseq abort; a handler that rewrote the signal
             * context's PC). Its registers go back, not its PC.
             */
            DBG("vcpu %d session %" PRIu64 " abandoned with the token at %#" PRIx64 "\n",
                cs->cpu_index, h->s ? h->s->id : 0, pc);
            st.abandoned++;
            if (rec) {
                warn_rec();
            }
            release(cs, h, false);
            if (h->s) {
                finish(h->s, PANDA_INJECT_EABANDONED, &d);
            }
            g_free(h);
            leave(cs, &d, (uint64_t)-1, false);
        }
        back(cs, h, pc, rec, &d);
    }
    if (user > 0) {
        /*
         * A thread whose execve under REPLACE succeeded: the same task (its task key) in user
         * mode without the call's token, in another address space (where an ASID names one)
         */
        QTAILQ_FOREACH_SAFE(hn, &held, next, h) {
            if (hn->replace != INJ_K_EXEC || !hn->has_tkey) {
                continue;
            }
            if (keyed < 0) {
                keyed = task_key(cs, &key);
            }
            if (!keyed || key != hn->tkey ||
                (hn->token && inj_marker_get(cs, abi) == hn->token)) {
                continue;
            }
#ifndef INJ_ASID_PER_CPU
            if (asid == hn->asid) {
                continue;       /* still the old image (a handler over the call) */
            }
#endif
            DBG("vcpu %d session %" PRIu64 " execve succeeded: asid %#" PRIx64 " pc %#" PRIx64
                "\n", cs->cpu_index, hn->s ? hn->s->id : 0, asid, pc);
            execed(hn, &d);
        }
        /* held sets this thread can no longer come back to: it is at their own frame without
         * the token (a handler longjmp'd there) */
        QTAILQ_FOREACH_SAFE(hn, &held, next, h) {
            if (!hn->token || hn->abi != abi || hn->sp != sp) {
                continue;
            }
            if (keyed < 0) {
                keyed = task_key(cs, &key);
            }
            if (hn->has_tkey && keyed) {
                if (hn->tkey != key) {
                    continue;
                }
            } else {
#ifdef INJ_ASID_PER_CPU
                if (smp_many()) {
                    continue;   /* the ASID names no thread across vCPUs: the orphan timer */
                }
#endif
                if (hn->asid != asid) {
                    continue;
                }
            }
            DBG("vcpu %d asid %#" PRIx64 " session %" PRIu64 " abandoned at %#" PRIx64
                " (call returns to %#" PRIx64 ")\n", cs->cpu_index, asid,
                hn->s ? hn->s->id : 0, pc, hn->ret_pc);
            QTAILQ_REMOVE(&held, hn, next);
            nheld--;
            st.abandoned++;
            if (pc == hn->ret_pc || pc == hn->ret_pc - hn->len) {
                st.stale++;
            }
            if (hn->s) {
                finish(hn->s, PANDA_INJECT_EABANDONED, &d);
            }
            g_free(hn);
        }
    }

    /* A thread let go after a hold, back at its stack pointer past its call: no longer */
    for (unsigned i = 0; user > 0 && i < nresumed;) {
        if (resumed[i].pc != pc && resumed_is(cs, &resumed[i], asid, sp, &keyed, &key)) {
            resumed_del(i);
        } else {
            i++;
        }
    }

    /* A session for this boundary */
    QTAILQ_FOREACH(s, &sessions, next) {
        if (session_matches(cs, s, asid, now, &keyed, &key, sp, pc)) {
            break;
        }
    }
    if (!s) {
        goto out;
    }
    if (user < 0) {
        finish(s, PANDA_INJECT_EARCH, &d);
        goto out;
    }
    if (s->hold && !inj_can(cs, abi, pc)) {
        finish(s, PANDA_INJECT_EARCH, &d);      /* the call goes on */
        goto out;
    }
    if (!may_start() || !inj_can(cs, abi, pc)) {
        if (s->hold) {
            leave(cs, &d, (uint64_t)-1, false); /* a held thread stays at its trap */
        }
        goto out;
    }
    s->inflight = true;
    ask(cs, s, abi, 0, 0, &a);
    if ((a.r == PANDA_INJECT_CALL || a.r == PANDA_INJECT_REPLACE) && !may_start()) {
        /* a recording is starting: the call waits (the recording refuses it, or it failed) */
        s->has_pending = true;
        s->pending_kind = a.kind;
        s->pending = a.c;
        a.r = PANDA_INJECT_AGAIN;
    }
    if (a.r == PANDA_INJECT_CALL || a.r == PANDA_INJECT_REPLACE) {
        h = g_new0(Held, 1);
        h->seq = ++held_seq;
        h->asid = asid;
        h->sp = sp;
        h->csp = call_sp(abi, sp);
        h->pc = pc;
        h->ret_pc = pc;
        h->abi = abi;
        h->len = inj_len(cs, abi);
        h->has_tkey = task_key(cs, &h->tkey);
        h->s = s;
        h->call = a.c;
        inj_save(cs, &h->regs);
        if (stack_put(h, &a.c, &touch)) {
            st.calls++;
            if (a.kind == INJ_K_EXIT || a.kind == INJ_K_EXIT_GROUP) {
                go_exit(cs, h, a.kind, &d);
            }
            if (a.kind == INJ_K_EXEC) {
                exec_out(cs, h);
            }
            QTAILQ_INSERT_TAIL(&held, h, next);
            nheld++;
            go(cs, h, &d);
        }
        g_free(h);
        s->has_pending = true;
        s->pending_kind = a.kind;
        s->pending = a.c;
        a.r = PANDA_INJECT_AGAIN;
        a.touch = touch;
        a.touch_write = true;
    }
    /* nothing injected: nothing to put back but what next() changed */
    if (s->hold && a.r != PANDA_INJECT_AGAIN) {
        hold_end(cs, s, a.r, abi);
    }
    settle(s, a.r, !replay_analysis_write_allowed(), &d);
    if (a.touch != (uint64_t)-1 || (s->hold && a.r == PANDA_INJECT_AGAIN)) {
        /* the thread's own access, then this boundary again */
        leave(cs, &d, a.touch, a.touch_write);
    }
out:
    update_loop_bit();
    qemu_mutex_unlock(&lock);
    complete(&d);
}

/* syscall-pair.c: the entry being delivered on a vCPU */
uint32_t *panda_sc_entry_st_of(CPUState *cpu);
PandaSyscallCall *panda_sc_entry_call_of(CPUState *cpu);
#define SC_ENTRY_ON 1       /* as syscall-pair-int.h's */
#define SC_ENTRY_HELD 2

int panda_inject_entry_state(void)
{
    uint32_t *st = panda_sc_entry_st_of(current_cpu);

    if (!st || !(*st & SC_ENTRY_ON) || !panda_sc_entry_call_of(current_cpu)) {
        return 0;
    }
    return *st & PANDA_SYSCALL_RESUMED ? 2 : 1;
}

int panda_inject_hold(CPUState *cpu, uint64_t timeout_ns, panda_inject_next_fn next,
                      panda_inject_done_fn done, void *opaque, uint64_t *id)
{
    PandaSyscallCall *c = panda_sc_entry_call_of(current_cpu);
    uint64_t sp;
    Session *s;
    int abi, r;

    switch (panda_inject_entry_state()) {
    case 0:
        return PANDA_INJECT_ENOTHERE;
    case 2:
        return PANDA_INJECT_ERESUMED;
    }
    if (!cpu || cpu != current_cpu) {
        return PANDA_INJECT_ENOTHERE;
    }
    if (*panda_sc_entry_st_of(cpu) & SC_ENTRY_HELD) {
        return PANDA_INJECT_EBUSY;
    }
    inject_init();
    if (inj_user(cpu, &sp, &abi) != 1) {
        return PANDA_INJECT_EARCH;
    }
    s = g_new0(Session, 1);
    s->hold = true;
    s->hold_has_key = task_key(cpu, &s->hold_key);
    s->hold_asid = panda_current_asid(cpu);
    s->hold_sp = sp;
    s->hold_pc = c->pc;
    s->hold_ret_pc = c->pc + c->len;
    s->hold_call.nr = c->nr;
    memcpy(s->hold_call.args, c->args, sizeof(s->hold_call.args));
    s->hold_call.nargs = -1;
    s->kind = s->hold_has_key ? PANDA_INJECT_TARGET_TASK : PANDA_INJECT_TARGET_ASID;
    s->target = s->hold_has_key ? s->hold_key : s->hold_asid;
    s->next_fn = next;
    s->done_fn = done;
    s->opaque = opaque;
#if defined(TARGET_MIPS)
    if (!s->hold_has_key && smp_many()) {
        g_free(s);
        return PANDA_INJECT_EARCH;      /* the thread can't be told on another vCPU */
    }
#endif
    r = submit_common(s, timeout_ns, id);
    if (r == PANDA_INJECT_QUEUED) {
        *panda_sc_entry_st_of(cpu) |= SC_ENTRY_HELD;
        qemu_mutex_lock(&lock);
        st.holds++;
        qemu_mutex_unlock(&lock);
    }
    return r;
}

/* At an entry from a translated trap site, while threads were let go after a hold */
uint32_t panda_inject_resumed_take(CPUState *cpu, uint64_t pc)
{
    uint64_t sp, key = 0, asid;
    int abi, keyed = -1;
    uint32_t f = 0;

    if (inj_user(cpu, &sp, &abi) != 1) {
        return 0;
    }
    asid = panda_current_asid(cpu);
    qemu_mutex_lock(&lock);
    for (unsigned i = 0; i < nresumed; i++) {
        if (resumed[i].pc == pc && resumed_is(cpu, &resumed[i], asid, sp, &keyed, &key)) {
            f = PANDA_SYSCALL_RESUMED;  /* kept: a restart of the call is the call's too */
            st.resumed++;
            break;
        }
    }
    qemu_mutex_unlock(&lock);
    return f;
}

#else

void panda_inject_service(CPUState *cs)
{
}

int panda_inject_entry_state(void)
{
    return 0;
}

int panda_inject_hold(CPUState *cpu, uint64_t timeout_ns, panda_inject_next_fn next,
                      panda_inject_done_fn done, void *opaque, uint64_t *id)
{
    return PANDA_INJECT_EARCH;
}

uint32_t panda_inject_resumed_take(CPUState *cpu, uint64_t pc)
{
    return 0;
}

#endif

uint32_t panda_inject_resumed_n;

/* A snapshot load or reset: the state the held registers belong to is gone */
void panda_inject_cancel_all(void)
{
    DoneList d = QTAILQ_HEAD_INITIALIZER(d);
    Held *h;
    Session *s;

    if (!qatomic_read(&inited)) {
        return;
    }
    qemu_mutex_lock(&lock);
    while ((h = QTAILQ_FIRST(&held))) {
        QTAILQ_REMOVE(&held, h, next);
        g_free(h);
    }
    nheld = 0;
    while ((s = QTAILQ_FIRST(&sessions))) {
        finish(s, PANDA_INJECT_ECANCELED, &d);
    }
    nresumed = 0;
    qatomic_set(&panda_inject_resumed_n, 0);
    record_pending = false;
    update_loop_bit();
    qemu_mutex_unlock(&lock);
    complete(&d);
}
