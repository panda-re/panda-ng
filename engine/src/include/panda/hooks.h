/*
 * PANDA hook points called from QEMU core and target code.
 *
 * With --enable-panda these are the dispatchers in panda/src/cb-support.c. Without it they are
 * empty inlines that return "no callback acted", so a default build compiles every hook site
 * away and is identical to one without PANDA.
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */
#ifndef PANDA_HOOKS_H
#define PANDA_HOOKS_H

#include "hw/core/cpu.h"

/* Bits of panda_loop_hooks: what the CPU loop calls into PANDA for. Nothing set, no call. */
#define PANDA_LOOP_EXCEPTION 1      /* a before_handle_exception callback is registered */
#define PANDA_LOOP_INJECT 2         /* injection sessions wait, or a thread is inside an injected
                                     * system call (include/panda/inject.h) */

#ifdef CONFIG_PANDA

/* Checked both before preparing a replay and after enabling replay, before any
 * guest execution. The second check closes registration/enable races. */
bool panda_callbacks_replay_safe(Error **errp);
bool panda_callbacks_record_safe(Error **errp);

struct qemu_plugin_tb;

extern uint32_t panda_loop_hooks;

static inline bool panda_loop_wants(uint32_t bits)
{
    return unlikely(qatomic_read(&panda_loop_hooks) & bits);
}

/* A new vCPU's tcg_cflags: no chaining after panda_disable_tb_chaining() */
void panda_vcpu_init_cflags(CPUState *cpu);

void panda_callbacks_before_block_translate(CPUState *cpu, uint64_t pc);
void panda_callbacks_after_block_translate(CPUState *cpu, TranslationBlock *tb);
int32_t panda_callbacks_before_handle_exception(CPUState *cpu, int32_t exception_index);
/* true: a plugin vetoed the change, leave the old value in place */
bool panda_callbacks_asid_changed(CPUState *cpu, uint64_t oldval, uint64_t newval);
/* The guest writes @val (@size bytes: 4 or 8) to the register at @reg, which panda_current_asid
 * reads (x86 CR3, arm TTBRs, riscv satp, mips EntryHi). If the process identifier changes,
 * asid_changed runs with the old and new identifiers. true: a plugin vetoed the change, leave the
 * register alone; false: the caller writes it. */
bool panda_asid_reg_write(CPUState *cpu, void *reg, unsigned size, uint64_t val);
/* The three steps of a guest hypercall, for panda_handle_guest_hypercall(), under TCG and KVM.
 * It starts here, before anyone answers it: observe-only guest_hypercall callbacks run, and an
 * after_guest_hypercall observer gets @nr and @args as the guest issued them. Under KVM the vCPU
 * state is synchronized first if a callback is registered. */
void panda_guest_hypercall_begin(CPUState *cpu, uint64_t nr, const uint64_t args[6]);
/* The embedding API answered it with @ret: after_guest_hypercall runs. */
void panda_guest_hypercall_embedder_done(CPUState *cpu, uint64_t ret);
/* The embedding API declined it: the guest_hypercall callbacks, then after_guest_hypercall. true:
 * a plugin handled it and set the guest's registers itself; *@ret is the return register. */
bool panda_callbacks_guest_hypercall(CPUState *cpu, uint64_t *ret);
/* Whether a guest_hypercall or after_guest_hypercall callback is enabled */
bool panda_guest_hypercall_callbacks_enabled(void);
/* false after panda_disable_tb_chaining(): every TB returns to cpu_exec (CF_NO_GOTO_TB and
 * CF_NO_GOTO_PTR in each vCPU's tcg_cflags). The block-exec callbacks don't need it (they run from
 * the block's own code); kept for plugins that want it. */
bool panda_tb_chaining_enabled(void);
/* Flush the TBs if panda_do_flush_tb() asked and the flush has not run yet (it leaves the CPU loop,
 * which then looks the TB up again). The CPU loop does not call it: panda_do_flush_tb() queues the
 * flush as exclusive work. */
void panda_callbacks_before_find_fast(void);
/* Each main-loop iteration (pandare2 runs its queued snapshot/revert work here) */
void panda_callbacks_main_loop_wait(void);
/* After load_snapshot() restored a snapshot (loadvm, panda_revert, an rr start) */
void panda_callbacks_after_loadvm(CPUState *env);
/* qemu_loadvm_state() is about to load RAM (loadvm, an incoming migration): the RAM it writes
 * isn't logged dirty, and a failed load leaves it half written */
void panda_before_loadvm(void);
/* Stopped-vCPU destructive restore/reset boundary: cancel transient analysis,
 * independently of whether the transition subsequently succeeds. */
void panda_analysis_reset(void);
/* The CPU loop, between blocks, while PANDA_LOOP_INJECT is set: serve injection sessions. May
 * leave the loop (cpu_loop_exit) after changing the CPU state. */
void panda_inject_service(CPUState *cpu);
void panda_inject_cancel_all(void);
/* Starting a recording: false while a thread is inside an injected system call or a session is
 * choosing one; true stops new sessions from starting until panda_inject_record_settled() */
bool panda_inject_record_safe(Error **errp);
/* The recording that passed panda_inject_record_safe() started or failed */
void panda_inject_record_settled(void);
/* Set by the injector for the exception it raises: the system call is not the program's, so the
 * system-call entry sites do not report it. The exception's delivery takes it (and clears it). */
extern __thread bool panda_inject_raising;
static inline bool panda_inject_take_raising(void)
{
    bool r;

    /* the flag is only ever set while a call is out, which keeps the loop bit set */
    if (likely(!panda_loop_wants(PANDA_LOOP_INJECT))) {
        return false;
    }
    r = panda_inject_raising;

    panda_inject_raising = false;
    return r;
}

#else

static inline bool panda_callbacks_replay_safe(Error **errp) { return true; }
static inline bool panda_callbacks_record_safe(Error **errp) { return true; }

static inline bool panda_loop_wants(uint32_t bits)
{
    return false;
}
static inline void panda_vcpu_init_cflags(CPUState *cpu) {}
static inline void panda_callbacks_before_block_translate(CPUState *cpu, uint64_t pc) {}
static inline void panda_callbacks_after_block_translate(CPUState *cpu, TranslationBlock *tb) {}
static inline int32_t panda_callbacks_before_handle_exception(CPUState *cpu,
                                                              int32_t exception_index)
{
    return exception_index;
}
static inline bool panda_tb_chaining_enabled(void)
{
    return true;
}
static inline void panda_callbacks_before_find_fast(void) {}
static inline void panda_callbacks_main_loop_wait(void) {}
static inline void panda_callbacks_after_loadvm(CPUState *env) {}
static inline void panda_before_loadvm(void) {}
static inline void panda_analysis_reset(void) {}
static inline void panda_inject_service(CPUState *cpu) {}
static inline void panda_inject_cancel_all(void) {}
static inline bool panda_inject_record_safe(Error **errp) { return true; }
static inline void panda_inject_record_settled(void) {}
static inline bool panda_inject_take_raising(void) { return false; }
static inline bool panda_callbacks_asid_changed(CPUState *cpu, uint64_t oldval, uint64_t newval)
{
    return false;
}
static inline bool panda_asid_reg_write(CPUState *cpu, void *reg, unsigned size, uint64_t val)
{
    return false;
}
static inline bool panda_callbacks_guest_hypercall(CPUState *cpu, uint64_t *ret)
{
    return false;
}
static inline bool panda_guest_hypercall_callbacks_enabled(void)
{
    return false;
}
static inline void panda_guest_hypercall_begin(CPUState *cpu, uint64_t nr,
                                               const uint64_t args[6])
{
}
static inline void panda_guest_hypercall_embedder_done(CPUState *cpu, uint64_t ret)
{
}

#endif

#endif
