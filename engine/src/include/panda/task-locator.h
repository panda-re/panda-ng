/*
 * The task locator: where the guest OS keeps the task that runs on a vCPU.
 *
 * Engine features that follow tasks below the level of OS introspection (system-call pairing,
 * panda/syscall-pair.h) need a value that tells the running task apart from the others, without
 * a kernel profile. The engine holds no OS recipe: an OS plugin registers a locator that says
 * where its kernel keeps that value. One locator at a time; registering only stores a pointer,
 * and nothing runs until a feature asks.
 *
 * A locator is not a process provider (panda/proc-provider.h). The process provider answers
 * which process runs and what it has mapped, and needs OS introspection with a kernel profile.
 * The locator answers which task (thread) runs, from the kernel's own entry code or registers,
 * and serves consumers below introspection. A plugin may later be both.
 *
 * Part of the generated plugin and binding headers (panda/plugin.h): a plugin that includes
 * panda.h has these declarations already, and including this file after it adds nothing.
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */
#if !defined(PANDA_TASK_LOCATOR_H) && !defined(PANDA_H)
#define PANDA_TASK_LOCATOR_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

struct CPUState;

/* --- Task keys --------------------------------------------------------------------------- */

/*
 * A task key is a value that is the same for every system call one task makes and differs
 * between tasks alive at the same time, read at the user/kernel boundary. No architecture has
 * a "current task" register; a key is where the OS keeps a per-task value:
 *   REG   the value of a register at the boundary (Linux: AArch64 SP_EL1 and AArch32 SP_svc,
 *         the task's kernel stack, banked while it runs in user mode; RISC-V sscratch, the task
 *         in user mode; 32-bit PowerPC SPRG3, &current->thread)
 *   WORD  a word in guest RAM that the locator's resolver locates for the current value of a base
 *         register (Linux: x86_64's per-CPU top-of-stack word, at an offset from KERNEL_GS_BASE;
 *         i386's TSS.sp1 at TR's base; ppc64's PACA kstack, at an offset from SPRG1; MIPS's
 *         kernelsp[cpu], for the CPU whose EBase it is; LoongArch's per-CPU kernelsp, at an offset
 *         from KS3). The engine maps the word once per vCPU and base value, and reads it through
 *         that mapping; a different base value, a reset or a snapshot load makes it resolve again.
 *         A word is 32 bits on the 32-bit targets that have WORD keys (i386, mips, mipsel), else
 *         64.
 */
enum {
    PANDA_TASK_KEY_NONE,
    PANDA_TASK_KEY_CALL,        /* (address-space root, user stack pointer) */
    PANDA_TASK_KEY_REG,
    PANDA_TASK_KEY_WORD,
};

enum {
    PANDA_TASK_REG_ARM_SP_EL1,          /* REG (aarch64) */
    PANDA_TASK_REG_X86_KERNEL_GS_BASE,  /* WORD's base (x86_64) */
    PANDA_TASK_REG_ARM_SP_SVC,          /* REG (arm): r13 of SVC mode */
    PANDA_TASK_REG_RISCV_SSCRATCH,      /* REG (riscv64, riscv32) */
    PANDA_TASK_REG_PPC_SPRG3,           /* REG (ppc) */
    PANDA_TASK_REG_X86_TR_BASE,         /* WORD's base (i386): the TSS's linear address */
    PANDA_TASK_REG_PPC_SPRG1,           /* WORD's base (ppc64): the PACA's address */
    PANDA_TASK_REG_MIPS_EBASE,          /* WORD's base (MIPS): CP0 EBase, constant per CPU (the
                                         * resolver reads the CPU's index itself) */
    PANDA_TASK_REG_LOONGARCH_KS3,       /* WORD's base (loongarch64): CSR KS3, the CPU's per-CPU
                                         * offset (Linux's PERCPU_BASE_KS) */
};

/*
 * The current task's key, as system-call pairing reads it: its type (PANDA_TASK_KEY_*; 0: none)
 * and value. Valid at the user/kernel boundary and in a system-call callback.
 */
uint32_t panda_task_key(struct CPUState *cpu, uint64_t *key);

/* WORD: the guest physical address of the key word for base value @base on @cpu, or 0 if it
 * cannot be located yet (early boot). Called on the vCPU's thread, at the boundary. */
typedef uint64_t (*PandaTaskKeyResolveFn)(void *ctx, struct CPUState *cpu, uint64_t base);

typedef struct PandaTaskKeyDecl {
    uint32_t size;              /* sizeof(PandaTaskKeyDecl) */
    uint32_t form;              /* PANDA_TASK_KEY_REG or _WORD; _NONE: the locator has no key */
    uint32_t reg;               /* PANDA_TASK_REG_*: REG's key, WORD's base */
    PandaTaskKeyResolveFn resolve;
    void *ctx;
} PandaTaskKeyDecl;

/* --- The locator ------------------------------------------------------------------------- */

typedef struct PandaTaskLocator {
    uint32_t size;              /* sizeof(PandaTaskLocator) */
    const char *name;
    PandaTaskKeyDecl key;       /* the task key; form NONE: none */
    /*
     * The running task's kernel object, in any mode: unique among live tasks, 0 when not known
     * (yet). Which object it is belongs to the locator (Linux on MIPS: the task's thread_info,
     * whose first member is the task_struct). Optional (NULL). Called on the vCPU's thread,
     * with the vCPU stopped in its block.
     */
    uint64_t (*current_task)(void *ctx, struct CPUState *cpu);
    void *ctx;                  /* current_task's */
} PandaTaskLocator;

/*
 * Register @l (kept by pointer: it must live until unregistered). 0, or -1 when a locator is
 * registered already or @l's key is not valid for this target. A system-call consumer takes the
 * key when it declares its first ABI: register before that (from init_plugin, before the
 * consumer's plugin declares).
 */
int panda_task_locator_register(const PandaTaskLocator *l);
/* Unregister @l (uninit_plugin; the vCPUs are stopped). Pairing that used its key goes back to
 * the call key. */
void panda_task_locator_unregister(const PandaTaskLocator *l);
/* The registered locator's name, or NULL when none is. */
const char *panda_task_locator_name(void);
/* The running task's kernel object (current_task above), or 0: no locator, no current_task, or
 * not known yet. */
uint64_t panda_task_current(struct CPUState *cpu);
/*
 * An identifier for the running task, for any OS and architecture: panda_task_current when a
 * locator is registered and returns nonzero, else panda_current_asid. Its kind depends on what
 * is loaded (a locator's task object, or the address-space identifier, which on MIPS is the
 * hardware ASID that the kernel recycles), so compare its values within one run only. Nothing
 * runs per block: each call reads the locator or the ASID.
 */
uint64_t panda_current_task_id(struct CPUState *cpu);

#ifdef __cplusplus
}
#endif

#endif
