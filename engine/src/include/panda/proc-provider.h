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
    /* The current process's name (comm) into buf, NUL-terminated. false when not known. */
    bool (*current_name)(CPUState *cpu, char *buf, size_t len);
    /* The program files mapped in the current process, sorted by base; *count set. NULL when
     * none. Freed with free_images. */
    PandaProcImage *(*current_images)(CPUState *cpu, uint32_t *count);
    void (*free_images)(PandaProcImage *images, uint32_t count);
    /* Start (true) or stop (false) calling panda_proc_task_switched and
     * panda_proc_program_started. Optional: without it, the engine only sees address space
     * changes. */
    void (*watch)(bool on);
} PandaProcProvider;

/* Register @p (static storage) as the process provider; 0, or -1 when another one is registered. */
int panda_proc_provider_register(const PandaProcProvider *p);
void panda_proc_provider_unregister(const PandaProcProvider *p);

/* From the provider, while watching: @cpu now runs another task (after the switch). */
void panda_proc_task_switched(CPUState *cpu);
/* From the provider, while watching: the current process started a new program (exec), loaded
 * and named, before its first user instruction. Its address space is the new program's. */
void panda_proc_program_started(CPUState *cpu);

#ifdef __cplusplus
}
#endif

#endif /* PANDA_PROC_PROVIDER_H */
