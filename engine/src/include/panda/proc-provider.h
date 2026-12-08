/*
 * The engine's process provider interface.
 *
 * Engine features that attribute guest work to processes (per-process coverage,
 * panda_cov_procs_* in panda_api.h) need to know which process a vCPU runs and what it has mapped.
 * The engine does not read guest kernel structures itself: an OS introspection plugin registers a
 * provider with these operations, and reports task switches and program starts while the engine
 * asks it to (watch). One provider at a time; registering costs nothing until a feature uses it.
 *
 * All operations are called on the vCPU thread of @cpu, with the vCPU stopped in its current
 * block, and must not block on other vCPUs.
 */
#ifndef PANDA_PROC_PROVIDER_H
#define PANDA_PROC_PROVIDER_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef struct CPUState CPUState;

/* A program file mapped in a process: all mappings of one file, merged. */
typedef struct PandaProcImage {
    char *path;                     /* the file's path */
    uint64_t base, end;             /* its lowest mapping's start, its highest mapping's end */
    uint64_t exec_start, exec_end;  /* the extent of its executable mappings (0, 0: none) */
} PandaProcImage;

typedef struct PandaProcProvider {
    const char *name;
    /* The current process's key: its pid and start time (pids are reused, start times are not;
     * an exec keeps both). false when not known (yet). */
    bool (*current_key)(CPUState *cpu, int32_t *pid, uint64_t *start_time);
    /* The current process's name into buf, NUL-terminated: its thread group leader's comm (what
     * ps shows for the process; a thread's own name does not change it). false when not known. */
    bool (*current_name)(CPUState *cpu, char *buf, size_t len);
    /* The program files mapped in the current process, sorted by base; *count set. NULL when
     * none. Freed with free_images. */
    PandaProcImage *(*current_images)(CPUState *cpu, uint32_t *count);
    void (*free_images)(PandaProcImage *images, uint32_t count);
    /* Start (true) or stop (false) calling panda_proc_task_switched and
     * panda_proc_program_started. Optional: without it, per-process coverage is not available. */
    void (*watch)(bool on);
    /* Whether it can follow tasks, i.e. report every task switch and program start with the
     * process's key and name: PANDA_PROC_FOLLOW_*. *code (may be NULL) is set to the reason, a
     * panda_why: PANDA_WHY_NONE on YES, PANDA_WHY_PROVIDER_PAIRING while PENDING, and on NO the
     * kind of what is missing. On NO, *why (may be NULL) is set to what is missing in words, a
     * string valid while the provider is registered. Not called per block or per switch: when a
     * filter is added and after panda_proc_follow_changed. Optional: without it, the provider is
     * taken to follow tasks once it watches. */
    int (*can_follow)(int *code, const char **why);
    /* Start (true) or stop (false) calling panda_proc_renamed when a process is renamed (its
     * leader's comm written without an exec: prctl, a write to its comm file; and at an exec,
     * when the kernel names the process after the new program). The engine asks while a name
     * filter is registered, with watch on. Returns whether it reports renames; false (or no op)
     * when it cannot: the engine then reads the current process's name again at every task
     * switch while name filters are registered. Optional. */
    bool (*watch_names)(bool on);
} PandaProcProvider;

/* can_follow's answers. PENDING: not decided yet (an OS introspection provider that has not
 * paired its kernel description with the running kernel); filters are accepted meanwhile. */
enum {
    PANDA_PROC_FOLLOW_NO = -1,
    PANDA_PROC_FOLLOW_PENDING = 0,
    PANDA_PROC_FOLLOW_YES = 1,
};

/* Why something does not (yet) follow the guest's tasks: can_follow's reason codes, and the
 * engine's own (NO_PROVIDER and the ones after OTHER). The status records (PandaWatchStatus,
 * panda_api.h) carry them, with the text beside them. New codes go at the end. */
typedef enum panda_why {
    PANDA_WHY_NONE = 0,             /* nothing missing: it follows */
    PANDA_WHY_NO_PROVIDER,          /* no process provider is registered (filters wait for one) */
    PANDA_WHY_PROVIDER_PAIRING,     /* the provider has not paired with the running kernel yet */
    PANDA_WHY_ISF_MISMATCH,         /* the provider's kernel description is not this kernel's */
    PANDA_WHY_CAP_MISSING,          /* no way to read the current task, its pid or its name */
    PANDA_WHY_HOOK_FAILED,          /* the task-switch report could not be put in */
    PANDA_WHY_OTHER,                /* another reason: the text says */
    PANDA_WHY_TYPE_UNFILTERABLE,    /* the callback type's dispatcher checks no process filter */
    PANDA_WHY_FILTER_REMOVED,       /* none of its filters is registered any more */
    PANDA_WHY_DISABLED,             /* its owner disabled it */
    PANDA_WHY_STRICT_UNBOUND,       /* no provider once startup was over, in strict mode: startup
                                       failed (PANDA_EVENTS_STRICT) */
} panda_why;

/* Register @p (static storage) as the process provider; 0, or -1 when another one is registered. */
int panda_proc_provider_register(const PandaProcProvider *p);
void panda_proc_provider_unregister(const PandaProcProvider *p);

/* From the provider, on any thread and with any of its locks held: what can_follow answers has
 * changed (decided, or the task-switch report could not be put in). With filters registered and
 * the answer NO, the engine logs why; holders see it in panda_proc_filter_status. */
void panda_proc_follow_changed(void);

/* From the provider, while watching: @cpu now runs another task (after the switch). */
void panda_proc_task_switched(CPUState *cpu);
/* From the provider, while watching: the current process started a new program (exec), loaded
 * and named, before its first user instruction. Its address space is the new program's. */
void panda_proc_program_started(CPUState *cpu);

/* From the provider, while watching names: the process (@pid, @start) was renamed to @name (NULL:
 * read it again when that process next runs). On the thread of @cpu, the vCPU that renamed it;
 * the process may run on another vCPU or none. */
void panda_proc_renamed(CPUState *cpu, int32_t pid, uint64_t start, const char *name);

#ifdef __cplusplus
}
#endif

#endif /* PANDA_PROC_PROVIDER_H */
