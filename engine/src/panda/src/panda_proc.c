/*
 * The process provider's registry and the engine's process filters.
 *
 * An OS introspection plugin registers a provider (panda/proc-provider.h) and, while the engine
 * asks it to watch, reports task switches and program starts. Two consumers ask: per-process
 * coverage (panda_cov.c) and the process filters here (panda_api.h, panda_proc_filter_*).
 *
 * Filters: up to 64 specs (pid, names, name prefixes, an exact process). Per vCPU, a mask of the
 * filters its current process satisfies, set on the vCPU's thread when the provider reports a
 * switch or a program start, when coverage reads the process's name again, and after a snapshot
 * load, a fast restore or a reset. Each process key (pid, start time) has a cached entry with its
 * last name and its mask for the current set of filters (pf_gen), so the names are compared once
 * per process (and again after an exec, a rename or a change of filters), and a switch costs
 * a key read and a lookup. With no filter registered nothing runs per switch, and the provider
 * does not watch on the filters' behalf.
 *
 * A name is the process's (its thread group leader's comm). While a name filter is registered,
 * the provider reports renames (watch_names: prctl, a comm file, the name an exec gives), which
 * update the process's entry and every vCPU running it; a provider that cannot has the name read
 * again at every task switch instead. With no name filter, neither.
 *
 * Filters do not need a provider to exist yet: one added before any provider registers (a plugin
 * loaded later, or pandare2 loading osi_isf on demand) is kept, pending, and the provider adopts
 * every registered filter when it registers. Once startup is over, a filter that still has no
 * provider is named in the events registry's startup report (panda_events_startup_report), and
 * fails startup there in strict mode, like an unbound event subscription.
 *
 * A provider may not be able to follow tasks (an OS introspection plugin whose kernel description
 * is not this kernel's, or lacks what locates the current task or reports switches): it says so
 * through can_follow, asked when a filter is added and when the provider reports a change. While
 * it has not decided (it pairs with the kernel once that runs), filters are accepted; once it says
 * no, adding one fails with -EOPNOTSUPP, and if filters were registered, a warning names what is
 * missing (panda_proc_filter_status gives the same to their holders).
 */
#include "qemu/osdep.h"
#include "qemu/cutils.h"
#include "qemu/thread.h"
#include "qemu/main-loop.h"
#include "qemu/error-report.h"
#include "hw/core/cpu.h"
#include "system/reset.h"
#include "system/system.h"
#include "cpu.h"
#include "panda/plugin.h"
#include "panda/panda_api.h"
#include "panda/events.h"
#include "panda/panda_qemu_plugin_helpers.h"
#include "panda/callbacks/cb-support.h"
#include "panda-proc-int.h"

const PandaProcProvider *panda_proc_prov;

typedef struct PfFilter {
    uint32_t kind;
    int32_t pid;
    uint64_t start;
    char **names;               /* NAME, PREFIX */
} PfFilter;

typedef struct PfProc {
    int32_t pid;
    uint64_t start;
    uint64_t gen, mask;         /* mask: for the filters of generation gen */
    bool named;
    char name[64];
} PfProc;

/* per vCPU: one cache line each, written by that vCPU's thread only */
typedef struct PfVcpu {
    uint64_t mask;
    uint64_t start;             /* the key of the process the mask is for (keyed) */
    int32_t pid;
    bool keyed;
} QEMU_ALIGNED(64) PfVcpu;

#define PF_CACHE_MAX 8192       /* process entries kept (all are dropped when full) */

static QemuMutex pf_lock;       /* the filters, the cache, the watch count */
static PfFilter pf[PANDA_PROC_FILTER_MAX];
static uint64_t pf_used;        /* registered filters (read without the lock) */
static unsigned pf_named;       /* registered NAME and PREFIX filters */
static bool pf_poll_names;      /* name filters, and the provider does not report renames: the
                                   name is read again at every switch */
static uint64_t pf_gen = 1;
static GHashTable *pf_cache;    /* PfProc by key */
static PfVcpu pf_vcpu[PANDA_COV_MAX_CPUS];
static int pf_watchers;
static bool pf_reset_asked;
static const char *pf_told;     /* the provider's reason for NO last warned about */
static bool pf_cannot;          /* the provider said NO: every mask is 0 (a stale one never updates) */
static bool pf_startup_reported;    /* the startup report has asked about unbound filters */

static void pf_reset(void *opaque);

static void __attribute__((constructor)) pf_init(void)
{
    qemu_mutex_init(&pf_lock);
}

/* The reset handler, registered at the first filter, from the main loop (it needs the BQL). */
static void pf_reset_register(void *opaque)
{
    qemu_register_reset(pf_reset, NULL);
}

static void pf_machine_ready(Notifier *n, void *data)
{
    pf_reset_register(NULL);
}
static Notifier pf_machine_ready_notifier = { .notify = pf_machine_ready };

static inline PfVcpu *pf_v(CPUState *cpu)
{
    return &pf_vcpu[(unsigned)cpu->cpu_index % PANDA_COV_MAX_CPUS];
}

static void pf_refresh_all(void);

/* ---- the provider ---- */

/* A provider that can back filters: it reports switches (watch) and the current process. */
static bool pf_usable(const PandaProcProvider *p)
{
    return p && p->watch && p->current_key;
}

/* Renames reported (@on: a name filter is registered) or, if @p cannot, names read again at every
 * switch. Under the lock. */
static void pf_watch_names(const PandaProcProvider *p, bool on)
{
    bool reported = false;

    if (p && p->watch_names) {
        reported = p->watch_names(on) && on;
    }
    qatomic_set(&pf_poll_names, on && !reported);
}

int panda_proc_provider_register(const PandaProcProvider *p)
{
    if (panda_proc_prov && panda_proc_prov != p) {
        return -1;
    }
    qemu_mutex_lock(&pf_lock);
    qatomic_set(&panda_proc_prov, p);
    if (pf_watchers && p->watch) {
        p->watch(true);
    }
    pf_watch_names(p, pf_named > 0);
    qemu_mutex_unlock(&pf_lock);
    if (qatomic_read(&pf_used)) {
        /* filters added before it (pending) follow from here: ask whether it can, and evaluate
         * every vCPU's process */
        panda_proc_follow_changed();
        pf_refresh_all();
    }
    return 0;
}

void panda_proc_provider_unregister(const PandaProcProvider *p)
{
    if (panda_proc_prov != p) {
        return;
    }
    panda_cov_procs_stop();
    qemu_mutex_lock(&pf_lock);
    if (pf_watchers && p->watch) {
        p->watch(false);
    }
    pf_watch_names(p, false);
    qatomic_set(&panda_proc_prov, NULL);
    qatomic_set(&pf_told, NULL);
    qatomic_set(&pf_cannot, false);
    if (pf_cache) {
        g_hash_table_remove_all(pf_cache);
    }
    qemu_mutex_unlock(&pf_lock);
    /* the filters stay registered, pending: without a provider no process satisfies them, and
     * the next provider to register adopts them */
    pf_refresh_all();
}

void panda_proc_watch(bool on)
{
    const PandaProcProvider *p;

    qemu_mutex_lock(&pf_lock);
    p = panda_proc_prov;
    if (on ? pf_watchers++ == 0 : --pf_watchers == 0) {
        if (p && p->watch) {
            p->watch(on);
        }
    }
    qemu_mutex_unlock(&pf_lock);
}

/* The provider's can_follow (YES without one); on NO, *why is what is missing. *code (may be
 * NULL): the reason, a panda_why. */
static int pf_follow(const PandaProcProvider *p, int *code, const char **why)
{
    const char *w = NULL;
    int c = PANDA_WHY_NONE;
    int st = p->can_follow ? p->can_follow(&c, &w) : PANDA_PROC_FOLLOW_YES;

    if (st == PANDA_PROC_FOLLOW_NO && c == PANDA_WHY_NONE) {
        c = PANDA_WHY_OTHER;
    }
    if (code) {
        *code = c;
    }
    *why = st == PANDA_PROC_FOLLOW_NO ? (w ? w : "no reason given") : NULL;
    return st;
}

void panda_proc_follow_changed(void)
{
    const PandaProcProvider *p = qatomic_read(&panda_proc_prov);
    uint64_t used = qatomic_read(&pf_used);
    const char *why;
    bool no;

    /* no lock: the provider may call this from its watch, under pf_lock */
    if (!p) {
        return;
    }
    no = pf_follow(p, NULL, &why) == PANDA_PROC_FOLLOW_NO;
    if (qatomic_xchg(&pf_cannot, no) != no && used) {
        pf_refresh_all();
    }
    if (!no || !used || qatomic_xchg(&pf_told, why) == why) {
        return;
    }
    warn_report("process filters: %s cannot follow tasks: %s; the %d registered filters match "
                "no process", p->name, why, ctpop64(used));
}

int panda_proc_filter_status(const char **why)
{
    const PandaProcProvider *p = qatomic_read(&panda_proc_prov);
    const char *w = NULL;
    int rc;

    if (!pf_usable(p)) {
        w = "no process provider (an OS introspection plugin such as osi_isf); filters wait for one";
        rc = -ENODEV;
    } else {
        switch (pf_follow(p, NULL, &w)) {
        case PANDA_PROC_FOLLOW_NO:
            rc = -EOPNOTSUPP;
            break;
        case PANDA_PROC_FOLLOW_PENDING:
            rc = 0;
            break;
        default:
            rc = 1;
        }
    }
    if (why) {
        *why = w;
    }
    return rc;
}

static int pf_refuse(const PandaProcProvider *p, const char *why)
{
    warn_report("process filter refused: %s cannot follow tasks: %s", p->name, why);
    return -EOPNOTSUPP;
}

/* ---- the filters ---- */

static bool pf_name_is(const char *name, const char *w)
{
    return !strcmp(name, w) || (strlen(w) > 15 && strlen(name) == 15 && !strncmp(name, w, 15));
}

static bool pf_prefix_of(const char *name, const char *w)
{
    size_t n = strlen(w);

    if (n > 15) {
        return strlen(name) == 15 && !strncmp(name, w, 15);
    }
    return !strncmp(name, w, n);
}

/* The registered filters @e satisfies. Under the lock. */
static uint64_t pf_eval(const PfProc *e)
{
    uint64_t mask = 0;

    for (uint64_t u = pf_used; u; u &= u - 1) {
        int id = ctz64(u);
        const PfFilter *f = &pf[id];
        bool m = false;
        switch (f->kind) {
        case PANDA_PROC_FILTER_PID:
            m = e->pid == f->pid;
            break;
        case PANDA_PROC_FILTER_PROCESS:
            m = e->pid == f->pid && e->start == f->start;
            break;
        case PANDA_PROC_FILTER_NAME:
        case PANDA_PROC_FILTER_PREFIX:
            for (char **w = f->names; e->named && *w && !m; w++) {
                m = f->kind == PANDA_PROC_FILTER_NAME ? pf_name_is(e->name, *w)
                                                      : pf_prefix_of(e->name, *w);
            }
            break;
        }
        if (m) {
            mask |= 1ULL << id;
        }
    }
    return mask;
}

static guint pf_hash(gconstpointer k)
{
    const PfProc *e = k;
    return g_int64_hash(&e->start) ^ (guint)e->pid * 0x9e3779b1u;
}

static gboolean pf_equal(gconstpointer a, gconstpointer b)
{
    const PfProc *x = a, *y = b;
    return x->pid == y->pid && x->start == y->start;
}

/*
 * The mask of the process (@pid, @start) that @cpu runs. Its name: @name if given, else read from
 * the provider when a name filter needs it and it is not known or @reread (a program start).
 */
static uint64_t pf_lookup(CPUState *cpu, const PandaProcProvider *p, int32_t pid, uint64_t start,
                          bool reread, const char *name)
{
    PfProc probe = { .pid = pid, .start = start }, *e;
    uint64_t mask;

    qemu_mutex_lock(&pf_lock);
    if (!pf_cache) {
        pf_cache = g_hash_table_new_full(pf_hash, pf_equal, g_free, NULL);
    }
    e = g_hash_table_lookup(pf_cache, &probe);
    if (!e) {
        if (g_hash_table_size(pf_cache) >= PF_CACHE_MAX) {
            g_hash_table_remove_all(pf_cache);
        }
        e = g_new0(PfProc, 1);
        e->pid = pid;
        e->start = start;
        g_hash_table_add(pf_cache, e);
    }
    if (name) {
        if (!e->named || strcmp(e->name, name)) {
            pstrcpy(e->name, sizeof(e->name), name);
            e->named = true;
            e->gen = 0;
        }
    } else if (pf_named && (reread || !e->named) && p->current_name) {
        char buf[64] = "";
        if (p->current_name(cpu, buf, sizeof(buf)) && (!e->named || strcmp(e->name, buf))) {
            pstrcpy(e->name, sizeof(e->name), buf);
            e->named = true;
            e->gen = 0;
        }
    }
    if (e->gen != pf_gen) {
        e->mask = pf_eval(e);
        e->gen = pf_gen;
    }
    mask = e->mask;
    qemu_mutex_unlock(&pf_lock);
    return mask;
}

/* @cpu's mask is now @mask (on @cpu's thread). */
static void pf_set(CPUState *cpu, uint64_t mask)
{
    PfVcpu *v = pf_v(cpu);
    uint64_t old = v->mask;

    if (qatomic_read(&pf_cannot)) {
        mask = 0;
    }
    if (old != mask) {
        qatomic_set(&v->mask, mask);
        panda_block_gates_cpu(cpu);
        panda_callbacks_proc_filter_changed(cpu, old, mask);
    }
}

/* Evaluate @cpu's process (on @cpu's thread). */
static void pf_resolve(CPUState *cpu, bool reread)
{
    const PandaProcProvider *p = qatomic_read(&panda_proc_prov);
    uint64_t mask = 0;
    int32_t pid;
    uint64_t start;

    PfVcpu *v = pf_v(cpu);
    bool keyed = false;

    if (qatomic_read(&pf_used) && pf_usable(p) && p->current_key(cpu, &pid, &start)) {
        mask = pf_lookup(cpu, p, pid, start, reread, NULL);
        keyed = true;
        qatomic_set(&v->pid, pid);
        qatomic_set(&v->start, start);
    }
    qatomic_set(&v->keyed, keyed);
    pf_set(cpu, mask);
}

static void pf_resolve_work(CPUState *cpu, run_on_cpu_data d)
{
    pf_resolve(cpu, false);
}

/* Every vCPU evaluates its process again before its next block. */
static void pf_refresh_all(void)
{
    CPUState *cpu;

    CPU_FOREACH(cpu) {
        async_run_on_cpu(cpu, pf_resolve_work, RUN_ON_CPU_NULL);
    }
}

static void pf_reset(void *opaque)
{
    if (qatomic_read(&pf_used)) {
        pf_refresh_all();
    }
}

void panda_proc_filter_restored(void)
{
    if (qatomic_read(&pf_used)) {
        pf_refresh_all();
    }
}

uint64_t panda_proc_filter_note(CPUState *cpu, int32_t pid, uint64_t start, const char *name)
{
    uint64_t mask = 0;

    if (qatomic_read(&pf_used) && !qatomic_read(&pf_cannot)) {
        mask = pf_lookup(cpu, panda_proc_prov, pid, start, false, name);
    }
    if (cpu == current_cpu) {
        PfVcpu *v = pf_v(cpu);
        qatomic_set(&v->pid, pid);
        qatomic_set(&v->start, start);
        qatomic_set(&v->keyed, true);
        pf_set(cpu, mask);
    }
    return mask;
}

int panda_proc_filter_add(const PandaProcFilterSpec *s)
{
    const PandaProcProvider *p = qatomic_read(&panda_proc_prov);
    char **names = NULL;
    const char *why;
    bool first;
    int id;

    if (!s) {
        return -EINVAL;
    }
    if (!pf_usable(p)) {
        p = NULL;               /* none yet: the filter waits for one (pending) */
    } else if (pf_follow(p, NULL, &why) == PANDA_PROC_FOLLOW_NO) {
        return pf_refuse(p, why);
    }
    switch (s->kind) {
    case PANDA_PROC_FILTER_PID:
    case PANDA_PROC_FILTER_PROCESS:
        if (s->pid < 0) {
            return -EINVAL;
        }
        break;
    case PANDA_PROC_FILTER_NAME:
    case PANDA_PROC_FILTER_PREFIX: {
        GPtrArray *a = g_ptr_array_new();
        char **parts;
        if (!s->name) {
            g_ptr_array_free(a, true);
            return -EINVAL;
        }
        parts = g_strsplit(s->name, ",", -1);
        for (char **w = parts; *w; w++) {
            if (**w) {
                g_ptr_array_add(a, g_strdup(*w));
            }
        }
        g_strfreev(parts);
        if (!a->len) {
            g_ptr_array_free(a, true);
            return -EINVAL;
        }
        g_ptr_array_add(a, NULL);
        names = (char **)g_ptr_array_free(a, false);
        break;
    }
    default:
        return -EINVAL;
    }
    qemu_mutex_lock(&pf_lock);
    if (pf_used == ~0ULL) {
        qemu_mutex_unlock(&pf_lock);
        g_strfreev(names);
        return -ENOSPC;
    }
    id = ctz64(~pf_used);
    pf[id] = (PfFilter){ s->kind, s->pid, s->start, names };
    if (names && pf_named++ == 0) {
        pf_watch_names(p, true);
    }
    pf_gen++;
    first = !pf_used;
    qatomic_set(&pf_used, pf_used | 1ULL << id);
    if (!pf_reset_asked) {
        pf_reset_asked = true;
        if (qemu_get_aio_context()) {
            aio_bh_schedule_oneshot(qemu_get_aio_context(), pf_reset_register, NULL);
        } else {
            /* before the machine exists (a filter added before it runs): there is no main loop
             * and no reset machinery yet, and only this thread runs */
            qemu_add_machine_init_done_notifier(&pf_machine_ready_notifier);
        }
    }
    qemu_mutex_unlock(&pf_lock);
    if (first) {
        panda_proc_watch(true);
        /* watching puts in the provider's switch report, which may fail only now */
        if (p && pf_follow(p, NULL, &why) == PANDA_PROC_FOLLOW_NO) {
            panda_proc_filter_remove(id);
            return pf_refuse(p, why);
        }
    }
    pf_refresh_all();
    return id;
}

int panda_proc_filter_remove(int id)
{
    bool last;

    if (id < 0 || id >= PANDA_PROC_FILTER_MAX) {
        return -EINVAL;
    }
    qemu_mutex_lock(&pf_lock);
    if (!(pf_used & 1ULL << id)) {
        qemu_mutex_unlock(&pf_lock);
        return -EINVAL;
    }
    qatomic_set(&pf_used, pf_used & ~(1ULL << id));
    if (pf[id].names && --pf_named == 0) {
        pf_watch_names(panda_proc_prov, false);
    }
    g_strfreev(pf[id].names);
    pf[id] = (PfFilter){ 0 };
    pf_gen++;
    last = !pf_used;
    qemu_mutex_unlock(&pf_lock);
    if (last) {
        panda_proc_watch(false);
    }
    pf_refresh_all();
    return 0;
}

uint64_t panda_proc_filter_mask(CPUState *cpu)
{
    return qatomic_read(&pf_v(cpu)->mask);
}

bool panda_proc_filter_match(CPUState *cpu, int id)
{
    return (qatomic_read(&pf_v(cpu)->mask) >> (id & 63)) & 1;
}

/* ---- the provider's reports ---- */

void panda_proc_task_switched(CPUState *cpu)
{
    if (qatomic_read(&pf_used)) {
        pf_resolve(cpu, qatomic_read(&pf_poll_names));
    }
    panda_cov_task_switched(cpu);
}

void panda_proc_program_started(CPUState *cpu)
{
    if (qatomic_read(&pf_used)) {
        pf_resolve(cpu, true);  /* the process has the new program's name */
    }
    panda_cov_program_started(cpu);
}

void panda_proc_renamed(CPUState *cpu, int32_t pid, uint64_t start, const char *name)
{
    PfProc probe = { .pid = pid, .start = start }, *e;
    CPUState *c;

    if (!qatomic_read(&pf_named) || qatomic_read(&pf_cannot)) {
        return;
    }
    qemu_mutex_lock(&pf_lock);
    e = pf_cache ? g_hash_table_lookup(pf_cache, &probe) : NULL;
    if (e && name && e->named && !strcmp(e->name, name)) {
        qemu_mutex_unlock(&pf_lock);
        return;                 /* the same name: nothing changes */
    }
    if (e) {
        e->named = name != NULL;
        if (name) {
            pstrcpy(e->name, sizeof(e->name), name);
        }
        e->gen = 0;
    } else if (name && pf_cache && g_hash_table_size(pf_cache) < PF_CACHE_MAX) {
        /* not cached (no vCPU ran it since the filters changed): keep the name, which a read
         * now could still miss (a provider that reports before the kernel writes it) */
        e = g_new0(PfProc, 1);
        e->pid = pid;
        e->start = start;
        e->named = true;
        pstrcpy(e->name, sizeof(e->name), name);
        g_hash_table_add(pf_cache, e);
    }
    qemu_mutex_unlock(&pf_lock);
    /* the vCPUs running it evaluate it again: this one now, the others before their next block */
    CPU_FOREACH(c) {
        PfVcpu *v = pf_v(c);
        if (!qatomic_read(&v->keyed) || qatomic_read(&v->pid) != pid ||
            qatomic_read(&v->start) != start) {
            continue;
        }
        if (c == cpu && cpu == current_cpu) {
            pf_resolve(cpu, false);
        } else {
            async_run_on_cpu(c, pf_resolve_work, RUN_ON_CPU_NULL);
        }
    }
}

/* ---- the startup report ---- */

static void pf_describe(GString *out, int id, const PfFilter *f)
{
    g_string_append_printf(out, "  - process filter %d (", id);
    switch (f->kind) {
    case PANDA_PROC_FILTER_PID:
        g_string_append_printf(out, "pid %d", f->pid);
        break;
    case PANDA_PROC_FILTER_PROCESS:
        g_string_append_printf(out, "process %d started at %" PRIu64, f->pid, f->start);
        break;
    default: {
        g_autofree char *w = g_strjoinv(",", f->names);
        g_string_append_printf(out, "%s %s", f->kind == PANDA_PROC_FILTER_NAME ? "name" : "prefix", w);
    }
    }
    g_string_append(out, ")");
}

unsigned panda_proc_filter_unbound(GString *out)
{
    unsigned n = 0;

    qatomic_set(&pf_startup_reported, true);
    if (!qatomic_read(&pf_used) || pf_usable(qatomic_read(&panda_proc_prov))) {
        return 0;
    }
    qemu_mutex_lock(&pf_lock);
    for (uint64_t u = pf_used; u; u &= u - 1) {
        pf_describe(out, ctz64(u), &pf[ctz64(u)]);
        g_string_append(out, " is pending: no process provider is registered (an OS introspection "
                             "plugin such as osi_isf); it matches no process until one loads\n");
        n++;
    }
    qemu_mutex_unlock(&pf_lock);
    return n;
}

/* ---- status records: computed when asked, from what the filters already keep ---- */

const char *panda_why_name(int code)
{
    static const char *const names[] = {
        [PANDA_WHY_NONE] = "none",
        [PANDA_WHY_NO_PROVIDER] = "no_provider",
        [PANDA_WHY_PROVIDER_PAIRING] = "provider_pairing",
        [PANDA_WHY_ISF_MISMATCH] = "isf_mismatch",
        [PANDA_WHY_CAP_MISSING] = "cap_missing",
        [PANDA_WHY_HOOK_FAILED] = "hook_failed",
        [PANDA_WHY_OTHER] = "other",
        [PANDA_WHY_TYPE_UNFILTERABLE] = "type_unfilterable",
        [PANDA_WHY_FILTER_REMOVED] = "filter_removed",
        [PANDA_WHY_DISABLED] = "disabled",
        [PANDA_WHY_STRICT_UNBOUND] = "strict_unbound",
    };

    return code >= 0 && code < (int)ARRAY_SIZE(names) && names[code] ? names[code] : "unknown";
}

/* What a status is decided from: the provider, as pf_status_in reads it. */
typedef struct PfStatusIn {
    const char *prov;           /* the provider's name; NULL: none is registered */
    bool usable;                /* it reports task switches and the current process */
    int follow;                 /* its can_follow answer, PANDA_PROC_FOLLOW_* (usable only) */
    int code;                   /* its reason, a panda_why */
    const char *why;            /* its reason in words (NO) */
    bool after_startup, strict; /* the startup report was made; PANDA_EVENTS_STRICT */
    bool reread_names;          /* name filters, and the provider does not report renames */
} PfStatusIn;

/* The decision, from @in alone (tests/static/proc_status.py compiles it on its own). */
static int pf_status_decide(const PfStatusIn *in, PandaWatchStatus *out)
{
    size_t n = sizeof(out->reason);

    out->code = PANDA_WHY_NONE;
    out->source = "engine";
    out->reason[0] = '\0';
    if (!in->prov || !in->usable) {
        bool failed = in->after_startup && in->strict;
        out->state = failed ? PANDA_WATCH_UNAVAILABLE : PANDA_WATCH_PENDING;
        out->code = failed ? PANDA_WHY_STRICT_UNBOUND : PANDA_WHY_NO_PROVIDER;
        snprintf(out->reason, n, "%s%s; %s",
                 in->prov ? in->prov : "no process provider is registered",
                 in->prov ? " cannot report task switches (no watch or current_key)"
                          : " (an OS introspection plugin such as osi_isf)",
                 failed ? "startup is over, so strict mode failed it (PANDA_EVENTS_STRICT=0 waits)"
                 : in->after_startup ? "still none after startup: it waits for one"
                 : "it waits for one");
        return out->state;
    }
    out->source = in->prov;
    switch (in->follow) {
    case PANDA_PROC_FOLLOW_NO:
        out->state = PANDA_WATCH_UNAVAILABLE;
        out->code = in->code == PANDA_WHY_NONE ? PANDA_WHY_OTHER : in->code;
        snprintf(out->reason, n, "%s cannot follow tasks: %s", in->prov,
                 in->why ? in->why : "no reason given");
        break;
    case PANDA_PROC_FOLLOW_PENDING:
        out->state = PANDA_WATCH_PENDING;
        out->code = in->code == PANDA_WHY_NONE ? PANDA_WHY_PROVIDER_PAIRING : in->code;
        snprintf(out->reason, n, "%s has not paired with the running kernel yet; it decides once "
                 "the kernel runs", in->prov);
        break;
    default:
        out->state = PANDA_WATCH_ACTIVE;
        if (in->reread_names) {
            snprintf(out->reason, n, "names are read again at every task switch: %s does not "
                     "report renames", in->prov);
        }
    }
    return out->state;
}

static void pf_status_in(PfStatusIn *in, bool named)
{
    const PandaProcProvider *p = qatomic_read(&panda_proc_prov);

    *in = (PfStatusIn){
        .prov = p ? p->name : NULL,
        .usable = pf_usable(p),
        .after_startup = qatomic_read(&pf_startup_reported),
        .strict = panda_events_strict(),
        .reread_names = named && qatomic_read(&pf_poll_names),
    };
    if (in->usable) {
        in->follow = p->can_follow ? p->can_follow(&in->code, &in->why) : PANDA_PROC_FOLLOW_YES;
    }
}

/* Whether any filter in @mask is a NAME or PREFIX filter. */
static bool pf_any_named(uint64_t mask)
{
    bool named = false;

    qemu_mutex_lock(&pf_lock);
    for (uint64_t u = mask & pf_used; u && !named; u &= u - 1) {
        named = pf[ctz64(u)].names != NULL;
    }
    qemu_mutex_unlock(&pf_lock);
    return named;
}

static void pf_ids(GString *s, uint64_t mask)
{
    for (uint64_t u = mask; u; u &= u - 1) {
        g_string_append_printf(s, "%s%d", u == mask ? "" : ", ", ctz64(u));
    }
}

int panda_proc_watch_status(PandaWatchStatus *out)
{
    PfStatusIn in;

    pf_status_in(&in, qatomic_read(&pf_named) > 0);
    return pf_status_decide(&in, out);
}

int panda_proc_filter_status_of(int id, PandaWatchStatus *out)
{
    PfStatusIn in;

    if (id < 0 || id >= PANDA_PROC_FILTER_MAX || !(qatomic_read(&pf_used) >> id & 1)) {
        return -EINVAL;
    }
    pf_status_in(&in, pf_any_named(1ULL << id));
    return pf_status_decide(&in, out);
}

int panda_proc_mask_status(uint64_t mask, PandaWatchStatus *out)
{
    uint64_t live = mask & qatomic_read(&pf_used);
    g_autoptr(GString) gone = g_string_new(NULL);
    PfStatusIn in;
    int st;

    pf_ids(gone, mask & ~live);
    if (!mask || !live) {
        out->state = mask ? PANDA_WATCH_UNAVAILABLE : PANDA_WATCH_ACTIVE;
        out->code = mask ? PANDA_WHY_FILTER_REMOVED : PANDA_WHY_NONE;
        out->source = "engine";
        snprintf(out->reason, sizeof(out->reason), mask
                 ? "none of its process filters is registered: %s removed" : "no process filter: "
                 "it runs in every process%s", gone->str);
        return out->state;
    }
    pf_status_in(&in, pf_any_named(live));
    st = pf_status_decide(&in, out);
    if (gone->len) {
        size_t l = strlen(out->reason);
        snprintf(out->reason + l, sizeof(out->reason) - l, "%sfilter%s %s removed",
                 l ? "; " : "", strchr(gone->str, ',') ? "s" : "", gone->str);
    }
    return st;
}
