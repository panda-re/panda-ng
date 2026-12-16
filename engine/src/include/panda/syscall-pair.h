/*
 * System calls paired in the engine: ABI declarations, task keys and return pairing.
 *
 * A consumer (one per run; the syscalls2 plugin) declares, as data, the system-call ABIs the
 * guest kernel serves. The engine then recognizes those traps, decodes their number and
 * arguments, keeps each call whose return is wanted in a pending set keyed by the calling
 * task, and pairs it with the return to user mode that completes it. The engine holds no
 * operating-system recipe: what it knows about a particular kernel (which numbers never
 * return, where a task's key lives) comes from the declarations.
 *
 * Pay for use. Nothing here runs, and translated code is unchanged, until an ABI is declared.
 * After a declaration, the trap sites of the declared forms test the number against the want
 * map in translated code (a byte load); the return-to-user sites check for a pending call
 * inline only while some number's return is wanted (the first arm flushes translations to add
 * the return sites, which then test an armed byte, so later arms and disarms flush nothing;
 * each arm and disarm drops the pending calls in exclusive work: a return made while they were
 * disarmed was not seen; an arm asked from an entry callback keeps that call if the callback
 * keeps it).
 *
 * Pairing. Every return to user mode (x86 SYSRET, SYSEXIT and IRET; ARM ERET and AArch32
 * exception returns; RISC-V SRET; MIPS ERET; PowerPC RFI, RFID and RFSCV) is a candidate. For the returning task's newest pending call:
 *   - at the call's return address (pc + len): its return;
 *   - at its restart address (the trap instruction, pc; for an ABI with ret_skip, the
 *     instruction it skips): its return, flagged RESTART (the kernel restarts it);
 *   - elsewhere in another address space, for a ctx_replace call (execve): the call ends
 *     (ENDED, no return value); in its own, it failed into a signal handler (below);
 *   - elsewhere, otherwise: a signal handler runs first; the call stays pending, and the
 *     handler's own calls stack above it.
 * A 0 return at the return address of a pending shared_child call (vfork, clone), made in the
 * caller's address space by another task (or under the caller's call key), is that child's
 * first return: it is delivered flagged CHILD and the caller's call stays pending.
 * noreturn calls (exit, exit_group, rt_sigreturn) are never kept. A task's entry drops the
 * calls of its key that cannot return any more: all of them if the newest saw no return of the
 * key since its entry (its task was killed while it waited, and the key is reused), and one a
 * signal handler left whose user stack pointer is the entry's (the handler jumped out of it).
 * The set is bounded: a full set evicts its oldest call (one left by a killed task). Reset,
 * snapshot load and fast restore empty it.
 *
 * These are the rules of POSIX kernels. An OS that calls back into user mode from inside a
 * system call and returns into the kernel (Windows user callbacks) needs further rule kinds.
 *
 * Targets: x86_64, i386, aarch64, arm, riscv32, riscv64, mips, mipsel, mips64, mips64el, ppc, ppc64,
 * loongarch64; TCG only. See docs/design/syscall-pairing.md.
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */
#ifndef PANDA_SYSCALL_PAIR_H
#define PANDA_SYSCALL_PAIR_H

#include <stdbool.h>
#include <stdint.h>

#include "panda/task-locator.h"

#ifdef __cplusplus
extern "C" {
#endif

struct CPUState;

/* --- ABI declarations -------------------------------------------------------------------- */

/* PandaSyscallAbi.form: which traps are this ABI's */
enum {
    PANDA_SYSCALL_FORM_X86_SYSCALL,     /* SYSCALL from 64-bit code at CPL 3 */
    PANDA_SYSCALL_FORM_X86_INT80,       /* INT 0x80 at CPL 3 (protected or long mode) */
    PANDA_SYSCALL_FORM_A64_SVC,         /* SVC from AArch64 EL0 */
    PANDA_SYSCALL_FORM_A32_SVC,         /* SVC from AArch32 EL0, under an AArch64 EL1 */
    PANDA_SYSCALL_FORM_X86_SYSENTER,    /* SYSENTER at CPL 3 */
    PANDA_SYSCALL_FORM_X86_SYSCALL32,   /* SYSCALL from 32-bit code in long mode at CPL 3 */
    PANDA_SYSCALL_FORM_RISCV_ECALL,     /* ECALL from U-mode */
    PANDA_SYSCALL_FORM_MIPS_SYSCALL,    /* SYSCALL in user mode */
    PANDA_SYSCALL_FORM_PPC_SC,          /* sc 0 in problem state, in the target's word size (on
                                         * ppc64: a 64-bit task, MSR[SF] set) */
    PANDA_SYSCALL_FORM_PPC_SC32,        /* sc 0 in problem state from a 32-bit task on ppc64 */
    PANDA_SYSCALL_FORM_PPC_SCV,         /* scv 0 in problem state (ppc64) */
    PANDA_SYSCALL_FORM_LOONGARCH_SYSCALL, /* SYSCALL at PLV 3 (loongarch64) */
    PANDA_SYSCALL_FORM_COUNT
};

/*
 * Registers are numbered in the form's instruction set: x86 as in ModRM (0 RAX, 1 RCX, 2 RDX,
 * 3 RBX, 4 RSP, 5 RBP, 6 RSI, 7 RDI, 8-15 R8-R15); AArch64 X0-X30; AArch32 R0-R14; RISC-V, MIPS
 * and PowerPC x0-x31, $0-$31 and r0-r31. The 32-bit forms (X86_INT80, X86_SYSENTER,
 * X86_SYSCALL32, A32_SVC, PPC_SC32, and RISCV_ECALL, MIPS_SYSCALL and PPC_SC on 32-bit targets)
 * deliver 32-bit numbers, arguments and return values (the return sign-extended). An argument
 * register PANDA_SYSCALL_ARG_MEM(r) is the word (of the form's width) in user memory at register
 * r's value plus arg_off[] bytes, read at the entry (0 if it cannot be read): Linux's 32-bit x86
 * vDSO passes argument 6 on the stack, MIPS o32 arguments 5 and 6 (16 and 20 bytes above $sp).
 *
 * err_flag: how a return reports an error besides its value. 0: by value alone (err_min).
 * PANDA_SYSCALL_ERR_REG(r): register r is not 0 after an error, and the value is the positive
 * error number (MIPS: $a3). PANDA_SYSCALL_ERR_PPC_SO: CR0.SO is set after an error, and r3 is the
 * positive error number (PowerPC sc; scv returns negative values). The engine delivers the
 * negated number then (the error range applies to it).
 *
 * ret_skip: the kernel returns past that many bytes after the trap, and restarts the call at the
 * instruction there. Linux's 32-bit vDSO (__kernel_vsyscall) follows its SYSENTER or SYSCALL with
 * an INT 0x80 (2 bytes): the kernel returns past it, and a restart runs it.
 *
 * Number sets are bitmaps of nbits + 1 bits (bit i: number i; bit nbits: every number not
 * below nbits, and negative ones). The engine copies them.
 */
typedef struct PandaSyscallAbi {
    uint32_t size;              /* sizeof(PandaSyscallAbi) */
    uint32_t id;                /* the consumer's (0-255), delivered as PandaSyscallCall.abi */
    uint32_t form;              /* PANDA_SYSCALL_FORM_* */
    uint32_t nbits;             /* 1 to 65536 */
    uint8_t nr_reg;             /* the number */
    uint8_t nr_width;           /* the number's width in the register: 32 (sign-extended,
                                 * as Linux reads it) or 64 */
    uint8_t ret_reg;            /* the return value */
    uint8_t nargs;              /* 0 to 6 */
    uint8_t arg_reg[6];
    uint8_t ret_skip;           /* 0, or the bytes after the trap the call returns past */
    int64_t err_min;            /* a return in [err_min, -1] is an error; 0: no error range */
    const uint8_t *noreturn;    /* never pending: no return (exit) or not one (rt_sigreturn) */
    const uint8_t *ctx_replace; /* a return elsewhere ends the call (a successful execve) */
    const uint8_t *shared_child;/* may start a child at the return address (vfork, clone) */
    uint8_t err_flag;           /* 0, PANDA_SYSCALL_ERR_REG(r) or PANDA_SYSCALL_ERR_PPC_SO */
    uint8_t arg_off[6];         /* PANDA_SYSCALL_ARG_MEM arguments: bytes above the register */
} PandaSyscallAbi;

#define PANDA_SYSCALL_ARG_MEM(r) (0x80 | (r))
#define PANDA_SYSCALL_ERR_REG(r) (0x80 | (r))
#define PANDA_SYSCALL_ERR_PPC_SO 1

/* --- Calls ------------------------------------------------------------------------------- */

/*
 * A call, as the consumer gets it at its entry and at its return. At the entry it is the
 * pending record itself (or, for a call not kept, the vCPU's delivery slot); at the return,
 * the record until the callback returns. data[] is the consumer's (panda_syscall_consumer's
 * data_size bytes): written at the entry, kept with the pending call, given back at its return.
 */
typedef struct PandaSyscallCall {
    uint64_t id;                /* unique in the run */
    int64_t nr;
    uint64_t args[6];
    uint64_t pc;                /* the trap instruction; the call returns to pc + len */
    uint64_t key;               /* the task key at the entry (keytype), or 0 */
    uint32_t len;               /* the trap's length, and the ABI's ret_skip */
    uint16_t vcpu;              /* the entry's */
    uint8_t abi;                /* PandaSyscallAbi.id */
    uint8_t keytype;            /* PANDA_TASK_KEY_* the call was kept under; 0 if not kept */
    uint64_t data[];
} PandaSyscallCall;

/* Delivery flags */
enum {
    PANDA_SYSCALL_RETURN  = 1u << 0,    /* a return (else the entry) */
    PANDA_SYSCALL_RESTART = 1u << 1,    /* returned to the restart address: the kernel restarts
                                         * the call (it traps again, a new call) */
    PANDA_SYSCALL_ERROR   = 1u << 2,    /* the value is in the ABI's error range */
    PANDA_SYSCALL_MOVED   = 1u << 3,    /* returned on another vCPU than it entered */
    PANDA_SYSCALL_CHILD   = 1u << 4,    /* a shared_child call's child: the call stays pending */
    PANDA_SYSCALL_ENDED   = 1u << 5,    /* a ctx_replace call ended elsewhere: no return value */
    PANDA_SYSCALL_RESUMED = 1u << 6,    /* an entry: the call an entry callback held
                                         * (panda_inject_hold) is made now, after the hold, or
                                         * again after the kernel restarted it */
};

/*
 * The consumer's callback, on the vCPU's thread (vCPUs call it concurrently). At an entry
 * (flags 0) the registers are those of the trapping code, before the trap; @ret is 0. At a
 * return (flags RETURN | ...) the return has completed (user mode, at its destination) and
 * @ret is the return value. The callback may read guest memory and registers, and change
 * registers (at the entry, before the kernel reads them). Returns are delivered for the calls
 * kept: the numbers whose return is wanted at the entry, or the calls their entry callback
 * keeps with panda_syscall_keep(). The engine calls it last (a tail call): an entry's callback
 * decides with panda_syscall_keep(), not a return value.
 */
typedef void (*PandaSyscallFn)(void *ctx, struct CPUState *cpu, PandaSyscallCall *call,
                               int64_t ret, uint32_t flags);

/*
 * From an entry's callback, for the call it was given: deliver its return (@keep) or not,
 * whatever its number's want said when it entered (a noreturn call is never kept). Nothing to do
 * when the call is kept already, or not (PandaSyscallCall.keytype): call it only to change
 * that. The call's data[] is kept as it is then: call it after writing them, and do not use
 * @call after it.
 */
void panda_syscall_keep(struct CPUState *cpu, PandaSyscallCall *call, bool keep);

/*
 * Become the consumer (one per run), before declaring: @data_size bytes (up to 1024) of
 * PandaSyscallCall.data per call. False if another owner is the consumer, or not TCG.
 * panda_syscall_consumer_release(), on the main thread with the vCPUs stopped (a plugin's
 * uninit), drops every pending call, the declarations and the wants; the trap and return sites
 * are translated again without them.
 */
bool panda_syscall_consumer(void *owner, PandaSyscallFn fn, void *ctx, uint32_t data_size);
void panda_syscall_consumer_release(void *owner);

/* Declare an ABI (one per form). Returns its handle (>= 0), or -1. */
int panda_syscall_abi_declare(void *owner, const PandaSyscallAbi *abi);

/* panda_syscall_want() */
enum {
    PANDA_SYSCALL_WANT_ENTRY  = 1u << 0,
    PANDA_SYSCALL_WANT_RETURN = 1u << 1,
};

/*
 * What the consumer wants of number @nr (any number not below nbits, or negative: index nbits)
 * of ABI @abi: its entry, its return, both or neither. Any thread, any time; cheap enough to
 * call from the callback. A noreturn number's return is never wanted.
 */
void panda_syscall_want(int abi, int64_t nr, uint32_t want);

/*
 * Route number @nr of ABI @abi (any number not below nbits, or negative: index nbits): its
 * entries to @enter and its returns to @ret, with @ctx, instead of the consumer's function (NULL
 * for either: the consumer's). Set a number's route before its want, from the consumer's thread
 * (a delivery in flight reads the function and @ctx apart). A consumer that dispatches by number
 * itself routes each number to the function and data that handle it, without a lookup.
 */
void panda_syscall_route(int abi, int64_t nr, PandaSyscallFn enter, PandaSyscallFn ret,
                         void *ctx);
#define PANDA_SYSCALL_HAS_ROUTE 1


/* --- Task keys ---------------------------------------------------------------------------- */

/*
 * The task key forms and PandaTaskKeyDecl are in panda/task-locator.h. When the consumer declares
 * its first ABI, the engine takes the key of the registered task locator (an OS plugin's), if any;
 * a locator registered later is not used by this consumer. Without a locator, or while its
 * resolver cannot locate the word (0), pairing uses the call key: the address-space root (x86 CR3,
 * ARM TTBR0, RISC-V satp, the MIPS ASID, the PowerPC PID, LoongArch PGDL) with the user stack
 * pointer. It pairs a call with its return, but it is not a task identity (a task has several).
 * When the locator is unregistered (its plugin unloaded, vCPUs stopped), the pending calls go and
 * pairing uses the call key.
 *
 * Keys are reused once a task exits; a key identifies a live task. A call pending when its
 * task is killed stays until its set evicts it.
 */

/*
 * The consumer's own key, before its first ABI: @decl's form CALL pairs on the call key even
 * with a locator registered (tests); REG or WORD declares a key in place of the locator's
 * (deprecated: register a task locator instead). False if invalid for the target.
 */

bool panda_task_key_declare(void *owner, const PandaTaskKeyDecl *decl);

/* panda_task_key(), the current task's key, is in panda/task-locator.h. */

/* --- Counters ---------------------------------------------------------------------------- */

typedef struct PandaSyscallStats {
    uint64_t entries;           /* entries that reached the engine (number wanted) */
    uint64_t kept;              /* calls kept (return wanted) */
    uint64_t paired;            /* returns delivered (RESTART included) */
    uint64_t restarts;
    uint64_t children;          /* CHILD returns delivered */
    uint64_t ended;             /* ctx_replace calls ended elsewhere */
    uint64_t elsewhere;         /* returns elsewhere that left the call pending (signals) */
    uint64_t misses;            /* returns that found calls in their set but none of the key */
    uint64_t evicted;           /* calls dropped without a return: evicted from a full set, or
                                 * left by a task that cannot return to them */
    uint64_t not_kept;          /* calls that could not be kept (every way busy) */
    uint64_t resolves;          /* WORD resolver calls */
    uint64_t call_key;          /* calls kept under the call key while a WORD key was declared */
    uint64_t pending;           /* calls pending now */
} PandaSyscallStats;

void panda_syscall_stats(PandaSyscallStats *out);

#ifdef __cplusplus
}
#endif

#endif /* PANDA_SYSCALL_PAIR_H */
