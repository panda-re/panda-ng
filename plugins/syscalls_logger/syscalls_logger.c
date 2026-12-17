/*
 * syscalls_logger: every system call into a SQLite database.
 *
 * On syscalls2's raw tier (syscalls2_raw_add, load-info): the engine delivers only the numbers
 * logged, and only their returns, except the entries that carry strings or never return. The vCPU
 * threads do no SQLite work and no formatting: at a return they append one fixed-size record (the
 * call's words, its return value and the engine's flags), plus the payload bytes the payload mode
 * asks for, to their own buffer (a bump allocator in a large chunk). A writer thread takes full
 * chunks, joins a call's entry record (its strings) to its return by the engine's call id, and
 * inserts one row per call with prepared statements inside large transactions. Text
 * (argument and return representations, errno names) is made by SQL views when the database is
 * read, not on the hot path. README.md has the schema and the options.
 *
 * SPDX-License-Identifier: MIT
 */
#ifndef PLUGIN_MAIN
#define PLUGIN_MAIN
#endif
#include "panda.h"
#include "panda/syscall-pair.h"
#include "panda/task-locator.h"

#include <pthread.h>
#include <sqlite3.h>
#include <stdatomic.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#include "syscalls2/syscalls_ext_typedefs.h"
#include "syscalls2/syscalls2_info.h"
#include "syscalls2/syscalls2_ext.h"
#include "osi/osi_types.h"
#include "osi/osi_ext.h"

#include "errno_linux.h"
#include "syscalls_logger_int_fns.h"
/* The guest's errno numbers (the engine delivers a failed call's return as -errno on every arch) */
#if defined(TARGET_MIPS)
#define errno_tab errno_mips
#elif defined(TARGET_PPC)
#define errno_tab errno_ppc
#else
#define errno_tab errno_generic
#endif

#define LOGGER_VERSION "0.1"
#define MAX_VCPUS 256

bool init_plugin(void *self);
void uninit_plugin(void *self);

/* --- Records ------------------------------------------------------------------------------- */

enum { REC_ENTRY = 1, REC_CALL = 2, REC_PROC = 3 };
enum { DIR_IN = 0, DIR_OUT = 1 };

/* call.flags: the engine's delivery flags (panda/syscall-pair.h), and these */
#define F_NORETURN  (1u << 8)   /* a noreturn call (exit, exit_group, rt_sigreturn): its entry */
#define F_UNPAIRED  (1u << 9)   /* no return seen before the end of the run */

typedef struct rec_hdr {
    uint32_t kind;
    uint32_t size;              /* the record's, payloads included, a multiple of 8 */
} rec_hdr;

/* An entry: written only for a call whose entry carries strings, or that never returns */
typedef struct rec_entry {
    rec_hdr h;
    uint64_t cid;               /* the engine's call id: the same at the return */
    uint64_t pc;
    uint64_t task;
    uint64_t args[6];
    const syscall_info_t *info;
    int32_t nr;
    int16_t profile;
    uint16_t vcpu;
    uint32_t proc;
    uint8_t npay;
    uint8_t pad[3];
} rec_entry;

/* A call at its return (or its end: RESTART, ENDED, CHILD): its words, as at the entry, and its
 * return. e.npay counts its OUT payloads; has_entry: an entry record (its IN strings) was written
 * for it */
typedef struct rec_call {
    rec_entry e;
    int64_t ret;
    uint32_t flags;
    uint8_t has_entry;
    uint8_t pad[3];
} rec_call;

typedef struct rec_proc {
    rec_hdr h;
    uint64_t task;
    uint32_t proc;
    int32_t pid;
    char name[32];
} rec_proc;

typedef struct pay_hdr {
    uint32_t len;
    uint8_t arg, dir, trunc, pad;
} pay_hdr;

#define ALIGN8(x) (((x) + 7u) & ~(size_t)7u)

/* --- Chunks -------------------------------------------------------------------------------- */

typedef struct chunk {
    struct chunk *next;
    size_t used;
    uint8_t data[];
} chunk;

static size_t chunk_size = 4u << 20;
static size_t max_chunks = 64;
static bool on_full_drop = false;

static pthread_mutex_t pool_lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t pool_full_cv = PTHREAD_COND_INITIALIZER;  /* writer: a full chunk */
static pthread_cond_t pool_free_cv = PTHREAD_COND_INITIALIZER;  /* vCPU: a free chunk */
static chunk *full_head, *full_tail, *free_list;
static size_t nchunks;
static bool stopping;

static atomic_uint_fast64_t drops, waits, entries_seen, returns_seen;

typedef struct proc_slot {
    uint64_t task;
    uint32_t proc;
    uint32_t gen;
    int32_t pid;
    char name[32];
} proc_slot;

#define PROC_SLOTS 64
typedef struct vbuf {
    chunk *cur;
    proc_slot procs[PROC_SLOTS];
} __attribute__((aligned(64))) vbuf;
static vbuf vbufs[MAX_VCPUS];

static chunk *chunk_get_locked(void)
{
    chunk *c = free_list;

    if (c) {
        free_list = c->next;
    } else if (nchunks < max_chunks) {
        c = g_malloc(sizeof(chunk) + chunk_size);
        nchunks++;
    }
    if (c) {
        c->next = NULL;
        c->used = 0;
    }
    return c;
}

static void chunk_submit_locked(chunk *c)
{
    c->next = NULL;
    if (full_tail) {
        full_tail->next = c;
    } else {
        full_head = c;
    }
    full_tail = c;
    pthread_cond_signal(&pool_full_cv);
}

/* Room for @need bytes in @v's chunk: NULL when dropping */
static uint8_t *reserve(vbuf *v, size_t need)
{
    chunk *c = v->cur;

    if (likely(c && c->used + need <= chunk_size)) {
        return c->data + c->used;
    }
    pthread_mutex_lock(&pool_lock);
    chunk *n = chunk_get_locked();
    if (!n && !on_full_drop) {
        atomic_fetch_add_explicit(&waits, 1, memory_order_relaxed);
        while (!(n = chunk_get_locked())) {
            pthread_cond_wait(&pool_free_cv, &pool_lock);
        }
    }
    if (n) {
        if (c) {
            if (c->used) {
                chunk_submit_locked(c);
            } else {
                c->next = free_list;
                free_list = c;
            }
        }
        v->cur = c = n;
    }
    pthread_mutex_unlock(&pool_lock);
    if (!n) {
        atomic_fetch_add_explicit(&drops, 1, memory_order_relaxed);
        return NULL;
    }
    return c->data + c->used;
}

static inline void commit(vbuf *v, size_t size)
{
    v->cur->used += size;
}

/* --- Options ------------------------------------------------------------------------------- */

enum { PAY_NONE, PAY_STRINGS, PAY_BUFFERS };
static int payload_mode = PAY_STRINGS;
static uint32_t cap = 256;
static char *db_path;
static int procname_filter = -1;
static int raw_handle = -1;
static bool have_osi;

/* only= / exclude=: names (with or without sys_) or numbers, comma-separated */
static gchar **only_list, **exclude_list;
#define FILTER_NB 8192
#define MAX_PROFILES 32

static bool list_has(gchar **l, const syscall_info_t *info, int nr)
{
    for (; l && *l; l++) {
        char *end;
        long n = strtol(*l, &end, 0);

        if (**l && !*end) {
            if (n == nr) {
                return true;
            }
            continue;
        }
        if (info && info->name) {
            const char *nm = info->name;
            if (!strcmp(nm, *l) || (!strncmp(nm, "sys_", 4) && !strcmp(nm + 4, *l))) {
                return true;
            }
        }
    }
    return false;
}

static bool wanted(const syscall_info_t *info, int nr)
{
    return (!only_list || list_has(only_list, info, nr)) &&
           !(exclude_list && list_has(exclude_list, info, nr));
}

/* --- Payloads (vCPU thread) ---------------------------------------------------------------- */

/* A string at @addr into @p's data, up to cap bytes. Returns the payload's size, 0 if none. */
static size_t pay_str(CPUState *cpu, uint8_t *p, int arg, int dir, target_ulong addr)
{
    pay_hdr *ph = (pay_hdr *)p;
    char *d = (char *)(ph + 1);
    int n;

    if (!addr) {
        return 0;
    }
    n = panda_virtual_memory_read_str(cpu, addr, d, cap);
    if (n < 0) {
        n = -1 - n;         /* the bytes before the unreadable page */
        if (n <= 0) {
            return 0;
        }
        n = (int)strnlen(d, n);
        ph->trunc = 1;
    } else {
        ph->trunc = n >= (int)cap;
        if (n > (int)cap) {
            n = cap;
        }
    }
    ph->len = n;
    ph->arg = arg;
    ph->dir = dir;
    ph->pad = 0;
    return ALIGN8(sizeof(*ph) + n);
}

/* argv / envp: the strings NUL-separated, up to cap bytes and 64 entries */
static size_t pay_strv(CPUState *cpu, uint8_t *p, int arg, target_ulong addr, int wordsz)
{
    pay_hdr *ph = (pay_hdr *)p;
    char *d = (char *)(ph + 1);
    uint32_t len = 0;
    bool trunc = false;

    if (!addr) {
        return 0;
    }
    for (int i = 0; i < 64; i++) {
        uint64_t ptr = 0;
        uint8_t w[8];

        if (panda_virtual_memory_read(cpu, addr + i * wordsz, w, wordsz)) {
            trunc = true;
            break;
        }
        if (wordsz == 8) {
            memcpy(&ptr, w, 8);
        } else {
            uint32_t v32;
            memcpy(&v32, w, 4);
            ptr = v32;
        }
#if TARGET_BIG_ENDIAN
        ptr = wordsz == 8 ? __builtin_bswap64(ptr) : __builtin_bswap32((uint32_t)ptr);
#endif
        if (!ptr) {
            break;
        }
        if (len >= cap) {
            trunc = true;
            break;
        }
        int n = panda_virtual_memory_read_str(cpu, (target_ulong)ptr, d + len, cap - len);
        if (n < 0) {
            n = 0;
            trunc = true;
        } else if (n >= (int)(cap - len)) {
            len = cap;
            trunc = true;
            break;
        }
        len += n;
        d[len++] = 0;
    }
    ph->len = len;
    ph->arg = arg;
    ph->dir = DIR_IN;
    ph->trunc = trunc;
    ph->pad = 0;
    return ALIGN8(sizeof(*ph) + len);
}

/* @len bytes at @addr (clamped to cap, and to @addr's page when the rest cannot be read) */
static size_t pay_buf(CPUState *cpu, uint8_t *p, int arg, int dir, target_ulong addr, uint64_t len)
{
    pay_hdr *ph = (pay_hdr *)p;
    uint8_t *d = (uint8_t *)(ph + 1);
    bool trunc = false;

    if (!addr || !len) {
        return 0;
    }
    if (len > cap) {
        len = cap;
        trunc = true;
    }
    if (panda_virtual_memory_read(cpu, addr, d, (int)len)) {
        uint64_t in_page = 4096 - (addr & 4095);
        if (in_page >= len || panda_virtual_memory_read(cpu, addr, d, (int)in_page)) {
            return 0;
        }
        len = in_page;
        trunc = true;
    }
    ph->len = (uint32_t)len;
    ph->arg = arg;
    ph->dir = dir;
    ph->trunc = trunc;
    ph->pad = 0;
    return ALIGN8(sizeof(*ph) + len);
}

static inline bool is_strv(const syscall_info_t *info, int i)
{
    const char *n = info->argn ? info->argn[i] : NULL;
    return n && (!strcmp(n, "argv") || !strcmp(n, "envp"));
}

/* The most a record's payloads take */
static inline size_t pay_max(void)
{
    return 6 * ALIGN8(sizeof(pay_hdr) + cap + 1);
}

/*
 * Per call, how much of each pointer argument to read at the return: BR_RET the return value
 * (byte-count calls), BR_ARG argument (rule >> 2) (the buffer's length argument), BR_CAP cap bytes
 * (structs, buffers without a length), BR_NONE nothing. Worked out once per number.
 */
enum { BR_NONE, BR_RET, BR_ARG, BR_CAP };
typedef struct buf_rule {
    _Atomic uint8_t done;
    uint8_t r[6];
} buf_rule;
static buf_rule *rules[MAX_PROFILES];
static pthread_mutex_t rules_lock = PTHREAD_MUTEX_INITIALIZER;

static const char *const count_calls[] = {
    "sys_read", "sys_pread64", "sys_write", "sys_pwrite64", "sys_recvfrom", "sys_sendto",
    "sys_recv", "sys_send", "sys_readlink", "sys_readlinkat", "sys_getdents", "sys_getdents64",
    "sys_getrandom", "sys_getcwd", "sys_read_nocancel", NULL,
};

static bool len_name(const char *n)
{
    return n && (strstr(n, "len") || strstr(n, "count") || strstr(n, "size") ||
                 strstr(n, "bufsiz") || strstr(n, "nbytes"));
}

static void rule_make(const syscall_info_t *info, uint8_t *r)
{
    bool counts = false;

    for (int k = 0; info->name && count_calls[k]; k++) {
        counts |= !strcmp(info->name, count_calls[k]);
    }
    for (int i = 0; i < info->nargs && i < 6; i++) {
        r[i] = BR_NONE;
        if (info->argt[i] == SYSCALL_ARG_STRUCT_PTR) {
            r[i] = BR_CAP;
        } else if (info->argt[i] == SYSCALL_ARG_BUF_PTR) {
            r[i] = counts ? BR_RET : BR_CAP;
            for (int j = i + 1; !counts && j < info->nargs && j < 6; j++) {
                if (info->argt[j] < SYSCALL_ARG_BUF_PTR && len_name(info->argn ? info->argn[j] : NULL)) {
                    r[i] = BR_ARG | (j << 2);
                    break;
                }
            }
        }
    }
}

static const uint8_t *buf_rules(const syscall_info_t *info, int profile, int nr)
{
    static __thread uint8_t tmp[6];

    if (profile < 0 || profile >= MAX_PROFILES || nr < 0 || nr >= FILTER_NB) {
        rule_make(info, tmp);
        return tmp;
    }
    buf_rule *t = __atomic_load_n(&rules[profile], __ATOMIC_ACQUIRE);
    if (unlikely(!t)) {
        pthread_mutex_lock(&rules_lock);
        if (!(t = rules[profile])) {
            t = g_new0(buf_rule, FILTER_NB);
            __atomic_store_n(&rules[profile], t, __ATOMIC_RELEASE);
        }
        pthread_mutex_unlock(&rules_lock);
    }
    buf_rule *b = &t[nr];
    if (unlikely(!atomic_load_explicit(&b->done, memory_order_acquire))) {
        uint8_t r[6] = {0};
        rule_make(info, r);
        memcpy(b->r, r, 6);        /* the same bytes, whichever vCPU writes them */
        atomic_store_explicit(&b->done, 1, memory_order_release);
    }
    return b->r;
}

/* --- Processes (vCPU thread, with osi) ----------------------------------------------------- */

static atomic_uint proc_next = 1;
static atomic_uint exec_gen = 1;   /* bumped at each execve entry: names are read again */

static uint32_t proc_of(CPUState *cpu, vbuf *v, uint64_t task)
{
    proc_slot *s = &v->procs[(task >> 6) & (PROC_SLOTS - 1)];
    uint32_t gen = atomic_load_explicit(&exec_gen, memory_order_relaxed);

    if (likely(s->task == task && s->gen == gen && s->proc)) {
        return s->proc;
    }
    OsiProc *p = get_current_process(cpu);
    char name[32] = "[?]";
    int32_t pid = 0;

    if (p) {
        if (p->name) {
            g_strlcpy(name, p->name, sizeof(name));
        }
        pid = p->pid;
        free_osiproc(p);
    }
    if (s->task == task && s->proc && s->pid == pid && !strcmp(s->name, name)) {
        s->gen = gen;       /* unchanged */
        return s->proc;
    }
    uint8_t *r = reserve(v, sizeof(rec_proc));
    if (!r) {
        return 0;
    }
    rec_proc *rp = (rec_proc *)r;
    rp->h.kind = REC_PROC;
    rp->h.size = sizeof(rec_proc);
    rp->task = task;
    rp->proc = atomic_fetch_add_explicit(&proc_next, 1, memory_order_relaxed);
    rp->pid = pid;
    memcpy(rp->name, name, sizeof(name));
    commit(v, sizeof(rec_proc));
    s->task = task;
    s->gen = gen;
    s->proc = rp->proc;
    s->pid = pid;
    memcpy(s->name, name, sizeof(name));
    return rp->proc;
}

/* --- What is delivered ---------------------------------------------------------------------- */

/* No return comes: the tables' noreturn calls, and sigreturn (it returns to the interrupted code,
 * not to its caller; the engine never keeps it) */
static bool no_return(const syscall_info_t *info)
{
    return info && (info->noreturn || (info->name && (!strcmp(info->name, "sys_rt_sigreturn") ||
                                                      !strcmp(info->name, "sys_sigreturn"))));
}

/* A call whose entry is recorded: its IN strings are read there (an execve's are gone after it) */
static bool entry_strings(const syscall_info_t *info)
{
    if (payload_mode == PAY_NONE || !info || !info->argt) {
        return false;
    }
    for (int i = 0; i < info->nargs && i < 6; i++) {
        if (info->argt[i] == SYSCALL_ARG_STR_PTR) {
            return true;
        }
    }
    return false;
}

/* syscalls2_raw_add's pick, once per number at load: the returns of the calls logged; the entries
 * of those that carry strings or never return */
static uint32_t pick(void *opaque, int profile, int64_t nr, const syscall_info_t *info)
{
    if (nr < 0) {           /* the numbers beyond syscalls2's tables: no names */
        return only_list ? 0 : SYSCALLS2_RAW_RETURN;
    }
    if (!wanted(info, (int)nr)) {
        return 0;
    }
    if (no_return(info)) {
        return SYSCALLS2_RAW_ENTER;
    }
    return SYSCALLS2_RAW_RETURN | (entry_strings(info) ? SYSCALLS2_RAW_ENTER : 0);
}

/* --- syscalls2 callbacks (vCPU thread) ----------------------------------------------------- */

static inline vbuf *vb_of(CPUState *cpu)
{
    return &vbufs[cpu->cpu_index & (MAX_VCPUS - 1)];
}

/* The process row of the running task (with osi): its task key, or its id when not kept */
static inline uint32_t proc_now(CPUState *cpu, vbuf *v, uint64_t task)
{
    return have_osi ? proc_of(cpu, v, task ? task : panda_current_task_id(cpu)) : 0;
}

/* An entry that carries strings, or never returns */
static void sys_enter(CPUState *cpu, const PandaSyscallCall *call, const syscall_info_t *info)
{
    atomic_fetch_add_explicit(&entries_seen, 1, memory_order_relaxed);

    vbuf *v = vb_of(cpu);
    uint64_t task = call->key;      /* the engine's pairing key: a task keeps it across an execve */
    uint32_t proc = proc_now(cpu, v, task);

    /* the calls after an execve read the name again (the task keeps its key) */
    if (have_osi && info && info->name && !strncmp(info->name, "sys_execve", 10)) {
        atomic_fetch_add_explicit(&exec_gen, 1, memory_order_relaxed);
    }

    uint8_t *r = reserve(v, sizeof(rec_entry) + (payload_mode != PAY_NONE ? pay_max() : 0));
    if (!r) {
        return;
    }
    rec_entry *e = (rec_entry *)r;
    size_t size = sizeof(rec_entry);

    e->h.kind = REC_ENTRY;
    e->cid = call->id;
    e->pc = call->pc;
    e->task = task;
    memcpy(e->args, call->args, sizeof(e->args));
    e->info = info;
    e->nr = (int32_t)call->nr;
    e->profile = (int16_t)syscalls2_call_profile(call);
    e->vcpu = (uint16_t)cpu->cpu_index;
    e->proc = proc;
    e->npay = 0;
    memset(e->pad, 0, sizeof(e->pad));

    /* IN strings, read at the entry (an execve's are gone at its end) */
    if (payload_mode != PAY_NONE && info && info->argt) {
        for (int i = 0; i < info->nargs && i < 6; i++) {
            if (info->argt[i] != SYSCALL_ARG_STR_PTR) {
                continue;
            }
            size_t n = is_strv(info, i)
                ? pay_strv(cpu, r + size, i, (target_ulong)call->args[i], (int)sizeof(target_ulong))
                : pay_str(cpu, r + size, i, DIR_IN, (target_ulong)call->args[i]);
            if (n) {
                size += n;
                e->npay++;
            }
        }
    }
    e->h.size = (uint32_t)size;
    commit(v, size);
}

/* The raw tier's delivery (syscalls2_raw_add): an entry asked for, or a call's return or end */
static void sys_raw(void *opaque, CPUState *cpu, const PandaSyscallCall *call, int64_t ret,
                    uint32_t flags, const syscall_info_t *info)
{
    if (procname_filter >= 0 && !panda_proc_filter_match(cpu, procname_filter)) {
        return;
    }
    if (!(flags & PANDA_SYSCALL_RETURN)) {
        sys_enter(cpu, call, info);
        return;
    }
    atomic_fetch_add_explicit(&returns_seen, 1, memory_order_relaxed);

    vbuf *v = vb_of(cpu);
    if (have_osi && (flags & PANDA_SYSCALL_ENDED)) {
        atomic_fetch_add_explicit(&exec_gen, 1, memory_order_relaxed);
    }
    uint32_t proc = proc_now(cpu, v, call->key);
    bool bufs = payload_mode == PAY_BUFFERS && info && info->argt &&
                !(flags & (PANDA_SYSCALL_ENDED | PANDA_SYSCALL_RESTART));
    uint8_t *r = reserve(v, sizeof(rec_call) + (bufs ? pay_max() : 0));
    if (!r) {
        return;
    }
    rec_call *rc = (rec_call *)r;
    rec_entry *e = &rc->e;
    size_t size = sizeof(rec_call);

    e->h.kind = REC_CALL;
    e->cid = call->id;
    e->pc = call->pc;
    e->task = call->key;
    memcpy(e->args, call->args, sizeof(e->args));
    e->info = info;
    e->nr = (int32_t)call->nr;
    e->profile = (int16_t)syscalls2_call_profile(call);
    e->vcpu = (uint16_t)cpu->cpu_index;
    e->proc = proc;
    e->npay = 0;
    memset(e->pad, 0, sizeof(e->pad));
    rc->ret = ret;          /* MIPS and PowerPC sc: the engine negates a flagged error */
    rc->flags = flags;
    rc->has_entry = entry_strings(info);
    memset(rc->pad, 0, sizeof(rc->pad));

    /*
     * Buffers and structs, read at the return (buf_rules): a byte-count call's buffer its first
     * min(ret, cap) bytes (what read filled, what write took); another buffer up to its length
     * argument; a struct its first cap bytes after a success (its size is not in the tables).
     */
    if (bufs && ret >= 0) {
        const uint8_t *rule = buf_rules(info, e->profile, e->nr);
        for (int i = 0; i < info->nargs && i < 6; i++) {
            uint64_t len;

            switch (rule[i] & 3) {
            case BR_RET:
                len = (uint64_t)ret;
                break;
            case BR_ARG:
                len = call->args[rule[i] >> 2];
                break;
            case BR_CAP:
                len = cap;
                break;
            default:
                continue;
            }
            size_t n = pay_buf(cpu, r + size, i, DIR_OUT, (target_ulong)call->args[i], len);
            if (n) {
                size += n;
                e->npay++;
            }
        }
    }
    e->h.size = (uint32_t)size;
    commit(v, size);
}

/* --- Writer thread ------------------------------------------------------------------------- */

static sqlite3 *db;
static sqlite3_stmt *st_call, *st_pay, *st_def, *st_proc;
static pthread_t writer;
static int64_t next_row = 1;
static uint64_t rows, payload_rows, restarts, ended, unpaired, orphan_rets;
static uint64_t commits;
static GHashTable *pending;     /* cid -> rec_entry copy (payloads included): an entry with strings
                                 * whose return is not written yet */
static GHashTable *orphans;     /* cid -> GSList of rec_call copies: returns seen before their entry
                                 * record (another vCPU's chunk) */
static GHashTable *defs_seen;   /* (profile << 32 | nr) */

static void db_exec(const char *sql)
{
    char *err = NULL;

    if (sqlite3_exec(db, sql, NULL, NULL, &err) != SQLITE_OK) {
        fprintf(stderr, PANDA_MSG "syscalls_logger: %s: %s\n", err ? err : "?", sql);
        sqlite3_free(err);
    }
}

static void step(sqlite3_stmt *s)
{
    int rc = sqlite3_step(s);

    if (rc != SQLITE_DONE) {
        fprintf(stderr, PANDA_MSG "syscalls_logger: insert: %s\n", sqlite3_errmsg(db));
    }
    sqlite3_reset(s);
}

static void insert_def(const rec_entry *e)
{
    uint64_t k = ((uint64_t)(uint16_t)e->profile << 32) | (uint32_t)e->nr;

    if (g_hash_table_contains(defs_seen, (gpointer)(uintptr_t)k) || !e->info) {
        return;
    }
    g_hash_table_add(defs_seen, (gpointer)(uintptr_t)k);
    const syscall_info_t *in = e->info;
    sqlite3_stmt *s = st_def;
    int c = 1;

    sqlite3_bind_int(s, c++, e->profile);
    sqlite3_bind_int(s, c++, e->nr);
    sqlite3_bind_text(s, c++, in->name, -1, SQLITE_STATIC);
    sqlite3_bind_int(s, c++, in->nargs);
    sqlite3_bind_int(s, c++, in->noreturn);
    for (int i = 0; i < 6; i++) {
        if (i < in->nargs) {
            sqlite3_bind_text(s, c++, in->argn ? in->argn[i] : NULL, -1, SQLITE_STATIC);
            sqlite3_bind_int(s, c++, in->argt ? (int)in->argt[i] : 0);
            sqlite3_bind_text(s, c++, in->argtn ? in->argtn[i] : NULL, -1, SQLITE_STATIC);
        } else {
            sqlite3_bind_null(s, c++);
            sqlite3_bind_null(s, c++);
            sqlite3_bind_null(s, c++);
        }
    }
    step(s);
}

static void insert_payloads(int64_t id, const uint8_t *p, int n)
{
    for (int i = 0; i < n; i++) {
        const pay_hdr *ph = (const pay_hdr *)p;

        sqlite3_bind_int64(st_pay, 1, id);
        sqlite3_bind_int(st_pay, 2, ph->arg);
        sqlite3_bind_int(st_pay, 3, ph->dir);
        sqlite3_bind_blob(st_pay, 4, ph + 1, ph->len, SQLITE_STATIC);
        sqlite3_bind_int(st_pay, 5, ph->trunc);
        step(st_pay);
        payload_rows++;
        p += ALIGN8(sizeof(*ph) + ph->len);
    }
}

/*
 * One call row: the call @c at its return (NULL: none, @flags says why), its entry record @in (its
 * IN strings and the process at the entry; NULL: none written)
 */
static void insert_call(const rec_entry *in, const rec_call *c, uint32_t flags)
{
    const rec_entry *e = c ? &c->e : in;
    sqlite3_stmt *s = st_call;
    int64_t id = next_row++;
    int col = 1;
    uint32_t proc = in && in->proc ? in->proc : e->proc;

    insert_def(e);
    sqlite3_bind_int64(s, col++, id);
    sqlite3_bind_int64(s, col++, (int64_t)e->cid);
    sqlite3_bind_int(s, col++, e->vcpu);
    sqlite3_bind_int(s, col++, e->profile);
    sqlite3_bind_int(s, col++, e->nr);
    sqlite3_bind_int64(s, col++, (int64_t)e->pc);
    sqlite3_bind_int64(s, col++, (int64_t)e->task);
    for (int i = 0; i < 6; i++) {
#if defined(TARGET_MIPS)
        /* o32 (numbers 4000-4999): the fifth and later words are on the user stack, which the
         * engine does not capture */
        if (i >= 4 && e->nr >= 4000 && e->nr < 5000) {
            sqlite3_bind_null(s, col++);
            continue;
        }
#endif
        sqlite3_bind_int64(s, col++, (int64_t)e->args[i]);
    }
    if (c && !(c->flags & PANDA_SYSCALL_ENDED)) {
        sqlite3_bind_int64(s, col++, c->ret);
    } else {
        sqlite3_bind_null(s, col++);    /* an execve that ended has no return value */
    }
    sqlite3_bind_int(s, col++, (int)((c ? c->flags : 0) | flags));
    if (proc) {
        sqlite3_bind_int(s, col++, (int)proc);
    } else {
        sqlite3_bind_null(s, col++);
    }
    step(s);
    rows++;
    if (c) {
        restarts += !!(c->flags & PANDA_SYSCALL_RESTART);
        ended += !!(c->flags & PANDA_SYSCALL_ENDED);
    }
    if (in) {
        insert_payloads(id, (const uint8_t *)(in + 1), in->npay);
    }
    if (c) {
        insert_payloads(id, (const uint8_t *)(c + 1), c->e.npay);
    }
}

static void *copy_rec(const rec_hdr *h)
{
    return g_memdup2(h, h->size);
}

static void free_calls(gpointer l)
{
    g_slist_free_full(l, g_free);
}

/* An entry record: a noreturn call's row, or the strings its return's row takes */
static void w_entry(const rec_entry *e)
{
    if (no_return(e->info)) {
        insert_call(e, NULL, F_NORETURN);
        return;
    }
    GSList *waiting = g_hash_table_lookup(orphans, (gpointer)(uintptr_t)e->cid);
    bool done = false;

    if (waiting) {
        g_hash_table_steal(orphans, (gpointer)(uintptr_t)e->cid);
        for (GSList *l = waiting; l; l = l->next) {
            const rec_call *c = l->data;
            insert_call(e, c, 0);
            done |= !(c->flags & PANDA_SYSCALL_CHILD);  /* a child's return: the call goes on */
        }
        free_calls(waiting);
    }
    if (!done) {
        g_hash_table_insert(pending, (gpointer)(uintptr_t)e->cid, copy_rec(&e->h));
    }
}

/* A call's return or end */
static void w_call(const rec_call *c)
{
    if (!c->has_entry) {
        insert_call(NULL, c, 0);
        return;
    }
    rec_entry *e = g_hash_table_lookup(pending, (gpointer)(uintptr_t)c->e.cid);
    if (!e) {
        orphan_rets++;
        GSList *l = g_hash_table_lookup(orphans, (gpointer)(uintptr_t)c->e.cid);
        if (l) {
            g_hash_table_steal(orphans, (gpointer)(uintptr_t)c->e.cid);
        }
        g_hash_table_insert(orphans, (gpointer)(uintptr_t)c->e.cid,
                            g_slist_append(l, copy_rec(&c->e.h)));
        return;
    }
    insert_call(e, c, 0);
    if (!(c->flags & PANDA_SYSCALL_CHILD)) {
        g_hash_table_remove(pending, (gpointer)(uintptr_t)c->e.cid);
    }
}

static void w_proc(const rec_proc *p)
{
    sqlite3_bind_int(st_proc, 1, (int)p->proc);
    sqlite3_bind_int64(st_proc, 2, (int64_t)p->task);
    sqlite3_bind_int(st_proc, 3, p->pid);
    sqlite3_bind_text(st_proc, 4, p->name, -1, SQLITE_STATIC);
    step(st_proc);
}

static void w_chunk(const chunk *c)
{
    const uint8_t *p = c->data, *end = c->data + c->used;

    while (p < end) {
        const rec_hdr *h = (const rec_hdr *)p;

        switch (h->kind) {
        case REC_ENTRY:
            w_entry((const rec_entry *)h);
            break;
        case REC_CALL:
            w_call((const rec_call *)h);
            break;
        case REC_PROC:
            w_proc((const rec_proc *)h);
            break;
        }
        p += h->size;
    }
}

static double now(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return ts.tv_sec + ts.tv_nsec / 1e9;
}

static void *writer_main(void *arg)
{
    double last = now();
    uint64_t since = 0;

    db_exec("BEGIN");
    for (;;) {
        pthread_mutex_lock(&pool_lock);
        while (!full_head && !stopping) {
            struct timespec ts;
            clock_gettime(CLOCK_REALTIME, &ts);
            ts.tv_sec += 1;
            pthread_cond_timedwait(&pool_full_cv, &pool_lock, &ts);
            if (!full_head && rows != since && now() - last > 2) {
                break;
            }
        }
        chunk *c = full_head;
        if (c) {
            full_head = c->next;
            if (!full_head) {
                full_tail = NULL;
            }
        }
        bool done = !c && stopping;
        pthread_mutex_unlock(&pool_lock);

        if (c) {
            w_chunk(c);
            pthread_mutex_lock(&pool_lock);
            c->next = free_list;
            free_list = c;
            pthread_cond_broadcast(&pool_free_cv);
            pthread_mutex_unlock(&pool_lock);
        }
        /* Commit every million rows, and when idle for 2 s (readers see the rows so far) */
        if (rows - since >= 1000000 || (!c && rows != since && now() - last > 2)) {
            db_exec("COMMIT");
            db_exec("BEGIN");
            commits++;
            since = rows;
            last = now();
        }
        if (done) {
            break;
        }
    }
    return NULL;
}

/* --- Schema -------------------------------------------------------------------------------- */

static const char *schema =
    "PRAGMA journal_mode=OFF;"
    "PRAGMA synchronous=OFF;"
    "PRAGMA page_size=65536;"
    "CREATE TABLE meta(key TEXT PRIMARY KEY, value);"
    "CREATE TABLE syscall_def(abi INTEGER, nr INTEGER, name TEXT, nargs INTEGER, noreturn INTEGER,"
    " arg0_name TEXT, arg0_kind INTEGER, arg0_type TEXT, arg1_name TEXT, arg1_kind INTEGER,"
    " arg1_type TEXT, arg2_name TEXT, arg2_kind INTEGER, arg2_type TEXT, arg3_name TEXT,"
    " arg3_kind INTEGER, arg3_type TEXT, arg4_name TEXT, arg4_kind INTEGER, arg4_type TEXT,"
    " arg5_name TEXT, arg5_kind INTEGER, arg5_type TEXT, PRIMARY KEY(abi, nr)) WITHOUT ROWID;"
    "CREATE TABLE call(id INTEGER PRIMARY KEY, cid INTEGER, vcpu INTEGER, abi INTEGER,"
    " nr INTEGER, pc INTEGER, task INTEGER, arg0 INTEGER, arg1 INTEGER, arg2 INTEGER,"
    " arg3 INTEGER, arg4 INTEGER, arg5 INTEGER, ret INTEGER, flags INTEGER, proc INTEGER);"
    "CREATE TABLE payload(call_id INTEGER, arg INTEGER, dir INTEGER, data BLOB,"
    " truncated INTEGER, PRIMARY KEY(call_id, arg, dir)) WITHOUT ROWID;"
    "CREATE TABLE process(id INTEGER PRIMARY KEY, task INTEGER, pid INTEGER, name TEXT);"
    "CREATE TABLE errno(num INTEGER PRIMARY KEY, name TEXT, desc TEXT);";

/* argN_repr, as penguin's logger writes it: name=0x.. ; a string 0x..("..."); NULL [NULL] */
#define REPR(N)                                                                                  \
    "CASE WHEN d.nargs IS NULL OR " #N " >= d.nargs THEN '' ELSE "                              \
    "COALESCE(d.arg" #N "_name, 'arg" #N "') || '=' || CASE "                                   \
    "WHEN d.arg" #N "_kind >= 32 AND c.arg" #N " = 0 THEN '[NULL]' "                            \
    "WHEN d.arg" #N "_kind = 34 THEN printf('%#x', c.arg" #N ") || '(\"' || COALESCE((SELECT "   \
    "replace(CAST(data AS TEXT), char(0), ', ') FROM payload p WHERE p.call_id = c.id AND "      \
    "p.arg = " #N " AND p.dir = 0), '') || '\")' "                                               \
    "WHEN d.arg" #N "_kind >= 32 THEN printf('%#x', c.arg" #N ") || '(ptr)' "                    \
    "ELSE printf('%#x', c.arg" #N ") END END"
#define ARG(N) "CASE WHEN d.nargs IS NULL OR " #N " < d.nargs THEN c.arg" #N " ELSE 0 END"

static const char *views =
    "CREATE VIEW event AS SELECT c.id AS id, 'syscall' AS type,"
    " COALESCE(p.name, '[?]') AS procname, COALESCE(p.pid, 0) AS proc_id"
    " FROM call c LEFT JOIN process p ON p.id = c.proc;"
    "CREATE VIEW syscall AS SELECT c.id AS id,"
    " COALESCE(d.name, 'sys_' || c.nr) AS name, c.ret AS retno,"
    " CASE WHEN c.ret IS NULL THEN NULL"
    "  WHEN c.ret < 0 AND e.name IS NOT NULL THEN e.name || '(' || e.desc || ')'"
    "  WHEN c.ret < 0 THEN '-' || printf('%#x', -c.ret)"
    "  ELSE printf('%#x', c.ret) END AS retno_repr,"
    " " ARG(0) " AS arg0, " REPR(0) " AS arg0_repr,"
    " " ARG(1) " AS arg1, " REPR(1) " AS arg1_repr,"
    " " ARG(2) " AS arg2, " REPR(2) " AS arg2_repr,"
    " " ARG(3) " AS arg3, " REPR(3) " AS arg3_repr,"
    " " ARG(4) " AS arg4, " REPR(4) " AS arg4_repr,"
    " " ARG(5) " AS arg5, " REPR(5) " AS arg5_repr,"
    " COALESCE(p.name, '[?]') AS procname"
    " FROM call c LEFT JOIN syscall_def d ON d.abi = c.abi AND d.nr = c.nr"
    " LEFT JOIN errno e ON e.num = -c.ret"
    " LEFT JOIN process p ON p.id = c.proc;";

static sqlite3_stmt *prep(const char *sql)
{
    sqlite3_stmt *s = NULL;

    if (sqlite3_prepare_v3(db, sql, -1, SQLITE_PREPARE_PERSISTENT, &s, NULL) != SQLITE_OK) {
        fprintf(stderr, PANDA_MSG "syscalls_logger: %s: %s\n", sqlite3_errmsg(db), sql);
    }
    return s;
}

static void meta_set(const char *k, const char *v)
{
    sqlite3_stmt *s = prep("INSERT OR REPLACE INTO meta VALUES(?, ?)");
    sqlite3_bind_text(s, 1, k, -1, SQLITE_TRANSIENT);
    sqlite3_bind_text(s, 2, v, -1, SQLITE_TRANSIENT);
    step(s);
    sqlite3_finalize(s);
}

static void meta_int(const char *k, uint64_t v)
{
    sqlite3_stmt *s = prep("INSERT OR REPLACE INTO meta VALUES(?, ?)");
    sqlite3_bind_text(s, 1, k, -1, SQLITE_TRANSIENT);
    sqlite3_bind_int64(s, 2, (int64_t)v);
    step(s);
    sqlite3_finalize(s);
}

/* --- Plugin -------------------------------------------------------------------------------- */

static const char *payload_names[] = {"none", "strings", "buffers"};

bool init_plugin(void *self)
{
    panda_arg_list *args = panda_get_args("syscalls_logger");
    const char *s;

    db_path = g_strdup(panda_parse_string_opt(args, "db", "syscalls.db", "SQLite database to write"));
    s = panda_parse_string_opt(args, "payload", "strings",
                               "none, strings (string arguments), buffers (and buffers, capped)");
    if (!strcmp(s, "none")) {
        payload_mode = PAY_NONE;
    } else if (!strcmp(s, "strings")) {
        payload_mode = PAY_STRINGS;
    } else if (!strcmp(s, "buffers") || !strcmp(s, "strings+buffers")) {
        payload_mode = PAY_BUFFERS;
    } else {
        fprintf(stderr, PANDA_MSG "syscalls_logger: payload=%s: none, strings or buffers\n", s);
        return false;
    }
    cap = panda_parse_uint32_opt(args, "cap", 256, "bytes kept of each string or buffer");
    if (cap < 16) {
        cap = 16;
    }
    s = panda_parse_string_opt(args, "only", "", "calls to log: names or numbers, comma-separated");
    if (*s) {
        only_list = g_strsplit(s, ",", -1);
    }
    s = panda_parse_string_opt(args, "exclude", "", "calls not to log: names or numbers");
    if (*s) {
        exclude_list = g_strsplit(s, ",", -1);
    }
    s = panda_parse_string_opt(args, "on_full", "wait",
                               "buffers full: wait (the vCPU waits for the writer) or drop");
    on_full_drop = !strcmp(s, "drop");
    chunk_size = (size_t)panda_parse_uint64_opt(args, "chunk", 4u << 20, "bytes per buffer chunk");
    uint64_t mem = panda_parse_uint64_opt(args, "mem", 256u << 20, "most bytes buffered");
    const char *procname = panda_parse_string_opt(args, "procname", "",
                                                  "only these processes (names, comma-separated)");
    if (chunk_size < 64 * 1024 + 16 * (size_t)cap) {
        chunk_size = 64 * 1024 + 16 * (size_t)cap;
    }
    max_chunks = mem / chunk_size;
    if (max_chunks < 4) {
        max_chunks = 4;
    }
    panda_free_args(args);

    if (!panda_get_plugin_by_name("syscalls2")) {
        char *a[] = {(char *)"load-info=true"};
        panda_require_from_library("syscalls2", a, 1);
    }
    if (!init_syscalls2_api()) {
        fprintf(stderr, PANDA_MSG "syscalls_logger: no syscalls2 API\n");
        return false;
    }
    if (!get_syscall_meta()) {
        fprintf(stderr, PANDA_MSG "syscalls_logger: warning: syscalls2 was loaded without load-info:"
                " no call names or argument types\n");
    }
    have_osi = panda_get_plugin_by_name("osi") != NULL && init_osi_api();
    if (*procname) {
        PandaProcFilterSpec spec = {.kind = PANDA_PROC_FILTER_NAME, .name = procname};
        procname_filter = panda_proc_filter_add(&spec);
        if (procname_filter < 0) {
            fprintf(stderr, PANDA_MSG "syscalls_logger: procname=%s: no process filter (%d)\n",
                    procname, procname_filter);
            return false;
        }
    }

    unlink(db_path);
    if (sqlite3_open(db_path, &db) != SQLITE_OK) {
        fprintf(stderr, PANDA_MSG "syscalls_logger: %s: %s\n", db_path, sqlite3_errmsg(db));
        return false;
    }
    db_exec(schema);
    db_exec("BEGIN");
    sqlite3_stmt *se = prep("INSERT INTO errno VALUES(?, ?, ?)");
    for (size_t i = 0; i < sizeof(errno_tab) / sizeof(errno_tab[0]); i++) {
        sqlite3_bind_int(se, 1, errno_tab[i].no);
        sqlite3_bind_text(se, 2, errno_tab[i].name, -1, SQLITE_STATIC);
        sqlite3_bind_text(se, 3, errno_tab[i].desc, -1, SQLITE_STATIC);
        step(se);
    }
    sqlite3_finalize(se);
    db_exec("COMMIT");
    db_exec(views);

    st_call = prep("INSERT INTO call VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)");
    st_pay = prep("INSERT OR REPLACE INTO payload VALUES(?,?,?,?,?)");
    st_def = prep("INSERT OR IGNORE INTO syscall_def VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,"
                  "?,?,?,?)");
    st_proc = prep("INSERT OR REPLACE INTO process VALUES(?,?,?,?)");

    pending = g_hash_table_new_full(g_direct_hash, g_direct_equal, NULL, g_free);
    orphans = g_hash_table_new_full(g_direct_hash, g_direct_equal, NULL, free_calls);
    defs_seen = g_hash_table_new(g_direct_hash, g_direct_equal);
    pthread_create(&writer, NULL, writer_main, NULL);

    raw_handle = syscalls2_raw_add(sys_raw, NULL, pick);
    if (raw_handle < 0) {
        fprintf(stderr, PANDA_MSG "syscalls_logger: syscalls2's raw tier is not available here\n");
        return false;
    }
    return true;
}

static int cmp_cid(const void *a, const void *b)
{
    uint64_t x = (*(rec_entry *const *)a)->cid, y = (*(rec_entry *const *)b)->cid;
    return x < y ? -1 : x > y;
}

bool syscalls_logger_flush(void)
{
    if (!db) {
        return false;
    }
    syscalls2_raw_remove(raw_handle);
    if (procname_filter >= 0) {
        panda_proc_filter_remove(procname_filter);
    }

    /* The vCPUs are stopped: their partial chunks go to the writer, which then stops */
    pthread_mutex_lock(&pool_lock);
    for (int i = 0; i < MAX_VCPUS; i++) {
        if (vbufs[i].cur && vbufs[i].cur->used) {
            chunk_submit_locked(vbufs[i].cur);
            vbufs[i].cur = NULL;
        }
    }
    stopping = true;
    pthread_cond_broadcast(&pool_full_cv);
    pthread_mutex_unlock(&pool_lock);
    pthread_join(writer, NULL);

    /* Calls without a return: in entry order */
    GPtrArray *left = g_ptr_array_new();
    GHashTableIter it;
    gpointer k, v;
    g_hash_table_iter_init(&it, pending);
    while (g_hash_table_iter_next(&it, &k, &v)) {
        g_ptr_array_add(left, v);
    }
    g_ptr_array_sort(left, cmp_cid);
    for (guint i = 0; i < left->len; i++) {
        insert_call(left->pdata[i], NULL, F_UNPAIRED);
        unpaired++;
    }
    g_ptr_array_free(left, TRUE);
    /* Returns whose entry record never came (dropped): without their strings */
    uint64_t orphans_left = 0;
    g_hash_table_iter_init(&it, orphans);
    while (g_hash_table_iter_next(&it, &k, &v)) {
        for (GSList *l = v; l; l = l->next) {
            insert_call(NULL, l->data, 0);
            orphans_left++;
        }
    }

    PandaSyscallStats es;
    panda_syscall_stats(&es);
    meta_set("plugin", "syscalls_logger");
    meta_set("version", LOGGER_VERSION);
    meta_set("arch", TOSTRING(PANDA_TGT));
    meta_set("payload", payload_names[payload_mode]);
    meta_int("cap", cap);
    meta_set("on_full", on_full_drop ? "drop" : "wait");
    meta_int("chunk", chunk_size);
    meta_int("rows", rows);
    meta_int("payload_rows", payload_rows);
    meta_int("entries", atomic_load(&entries_seen));
    meta_int("returns", atomic_load(&returns_seen));
    meta_int("drops", atomic_load(&drops));
    meta_int("waits", atomic_load(&waits));
    meta_int("unpaired", unpaired);
    meta_int("restarts", restarts);
    meta_int("ended", ended);
    meta_int("orphan_returns_left", orphans_left);
    meta_int("engine_evicted", es.evicted);
    meta_int("engine_not_kept", es.not_kept);
    meta_int("osi", have_osi);
    db_exec("COMMIT");

    sqlite3_finalize(st_call);
    sqlite3_finalize(st_pay);
    sqlite3_finalize(st_def);
    sqlite3_finalize(st_proc);
    sqlite3_close(db);
    db = NULL;

    g_hash_table_destroy(pending);
    g_hash_table_destroy(orphans);
    g_hash_table_destroy(defs_seen);
    while (free_list) {
        chunk *c = free_list;
        free_list = c->next;
        g_free(c);
    }
    for (int i = 0; i < MAX_VCPUS; i++) {
        g_free(vbufs[i].cur);
        vbufs[i].cur = NULL;
    }
    for (int i = 0; i < MAX_PROFILES; i++) {
        g_free(rules[i]);
        rules[i] = NULL;
    }
    return true;
}

void uninit_plugin(void *self)
{
    syscalls_logger_flush();
    g_strfreev(only_list);
    g_strfreev(exclude_list);
    g_free(db_path);
}
