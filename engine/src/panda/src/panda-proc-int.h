/*
 * The process provider's registry and the process filters (panda_proc.c), as coverage
 * (panda_cov.c) uses them. Not an API.
 */
#ifndef PANDA_PROC_INT_H
#define PANDA_PROC_INT_H

#include "panda/proc-provider.h"

/* The registered provider, or NULL. */
extern const PandaProcProvider *panda_proc_prov;

/* Ask the provider to report task switches and program starts (on), or no longer on this
 * consumer's behalf (off). Counted: the provider watches while any consumer asks. */
void panda_proc_watch(bool on);

/* @cpu runs the process (@pid, @start) named @name (read by the caller): its filter mask, with
 * @name taken as the process's current name (a rename is seen here). On @cpu's thread. */
uint64_t panda_proc_filter_note(CPUState *cpu, int32_t pid, uint64_t start, const char *name);

/* Coverage's part of the provider's reports (panda_cov.c). */
void panda_cov_task_switched(CPUState *cpu);
void panda_cov_program_started(CPUState *cpu);

/* After a snapshot load or a fast restore: every vCPU's process is evaluated again. */
void panda_proc_filter_restored(void);

/*
 * For the events registry's startup report: with filters registered and no process provider, one
 * line per filter (each pending) appended to @out; the number of them. 0, and nothing appended,
 * otherwise.
 */
unsigned panda_proc_filter_unbound(GString *out);

#endif /* PANDA_PROC_INT_H */
