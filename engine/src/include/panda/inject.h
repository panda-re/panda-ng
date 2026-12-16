/* SPDX-License-Identifier: GPL-2.0-or-later */
#ifndef PANDA_INJECT_H
#define PANDA_INJECT_H
/*
 * System calls injected into a guest task: the task makes a sequence of system calls chosen by
 * the host, one at a time, each chosen after the previous one returned, and then continues as
 * if nothing had happened.
 *
 * A session names a target and a function, next(). The engine serves it at the next user-mode
 * instruction boundary of the target (the CPU loop, between blocks): it saves the thread's
 * registers and calls next(), which returns the first call; the thread enters the kernel as if
 * it had executed a system call instruction there, and when it is back in user mode at that
 * instruction next() gets the return value and returns the next call, or finishes. Then the
 * thread's registers are put back and done() runs. Between calls next() runs on the vCPU's
 * thread with the task current: it can read and write the task's memory (panda_guest_write_*),
 * and the guest's other vCPUs keep running.
 *
 * Targets:
 *   PANDA_INJECT_TARGET_ASID  any thread of the address space (panda_current_asid())
 *   PANDA_INJECT_TARGET_TASK  the thread whose task key (panda_task_key(), declared by the
 *                             syscall consumer: REG or WORD keys) is @target
 *   panda_inject_hold()       the task of a system-call entry callback, before its own call
 *                             (below)
 *
 * On MIPS and LoongArch an address space's ASID is not fixed: Linux gives the running address
 * space a new one when it flushes a large range of it (an munmap can) and at rollover, and the
 * ASIDs are per CPU. An ASID target can then go stale and time out: use a task target on MIPS;
 * LoongArch has no task key (no syscall consumer), so submit again on the current ASID.
 *
 * A thread that comes back from an injected call is recognized by a token the engine leaves in
 * a register system calls preserve (the marker: x86_64 r12, i386 ebp, AArch64 x28, AArch32 r8,
 * riscv s11, mips s7, ppc r30, loongarch s8), at the call's stack pointer and return address.
 * A signal delivered on the way out of the call runs its handler with the token still set;
 * it is left alone until the thread is back at the call. A thread that comes back at the call's
 * stack pointer with the token but at another PC (an rseq abort, a handler that rewrote the
 * signal context's PC) gets its registers back, but not its PC, and the session ends with
 * PANDA_INJECT_EABANDONED. A thread found back at its own stack pointer without the token (a
 * handler that longjmp'd) keeps the registers it has (the longjmp restored the callee-saved
 * ones), and the session ends with PANDA_INJECT_EABANDONED too. On i386 a call with six arguments
 * has no free register for the token: the thread is then recognized by its stack pointer and
 * return address alone. On MIPS o32 the thread's stack pointer is 32 bytes lower while a call is
 * out, and arguments 5 and 6 are 16 and 20 bytes above it: nothing of the thread's own stack is
 * written.
 *
 * A thread that never comes back (killed, or a handler that longjmp'd to another frame): its
 * saved registers are dropped 30 s (guest time; PANDA_INJECT_ORPHAN_MS) after its session ended
 * (stats.leaked). In a session without a deadline, they are dropped 30 s after the call went out,
 * and the session ends with PANDA_INJECT_EABANDONED. One that comes back later keeps the injected
 * call's registers: give a session whose calls block longer a longer timeout (or, without one, a
 * longer PANDA_INJECT_ORPHAN_MS). Until then, starting a recording is refused.
 *
 * Not saved: vector state a system call may discard. AArch64 system calls drop the SVE state
 * above the 128-bit V registers, and RISC-V ones the vector registers: a thread injected inside
 * SVE or RVV code loses that state, as it would if it had made the call itself there.
 *
 * rseq: a system call inside an rseq critical section is a bug the kernel catches with
 * CONFIG_DEBUG_RSEQ (SIGSEGV); an injection at a boundary inside one can trigger it.
 *
 * Guest-visible effects: the system calls themselves (seccomp, ptrace, audit and syscall
 * tracers see them), and whatever they do. The engine knows no system-call numbers: next()
 * gives them for the task's ABI (PandaInjectStep.abi). fork, vfork, clone and clone3 return
 * twice: the child would come back with the injected registers into a session it is not in, so
 * the engine refuses them by number for the task's ABI, as the kernel would decode the number
 * (truncated to 32 bits where it does, x32's, and on 64-bit MIPS every ABI's range), and MIPS
 * o32's indirect syscall: next() answering one ends the session, its registers back, with
 * PANDA_INJECT_EFORK. exit, exit_group, execve, execveat, sigreturn and rt_sigreturn never return
 * to the call: as a PANDA_INJECT_CALL they are refused the same way, with PANDA_INJECT_ENORETURN.
 *
 * Replacing the thread's continuation (PANDA_INJECT_REPLACE). This changes the guest's execution
 * flow: the thread does not go back to what it was doing. next() answers PANDA_INJECT_REPLACE
 * instead of PANDA_INJECT_CALL to inject one of these as the thread's last act:
 *   exit, exit_group   the saved registers are dropped and the session ends when the call goes
 *                      out: done(PANDA_INJECT_EXITED); the thread (exit) or its whole process
 *                      (exit_group) is gone. After exit_group, sessions still queued for that
 *                      address space end with PANDA_INJECT_ECANCELED (not on MIPS and
 *                      LoongArch, whose ASIDs name no address space across CPUs). Other threads
 *                      of the process inside injected calls are killed there; their registers
 *                      are dropped after the orphan time, as for any killed thread.
 *   execve, execveat   on success the process image is replaced: when the thread is first seen
 *                      in user mode in its new image, its saved registers are dropped and the
 *                      session ends with done(PANDA_INJECT_EXECED). The old image's other
 *                      threads inside injected calls are dropped (their sessions end
 *                      PANDA_INJECT_EABANDONED) and sessions queued for the old address space
 *                      end PANDA_INJECT_ECANCELED (not on MIPS and LoongArch). On failure execve
 *                      returns to the call like any call: next() gets its -errno (calls counts
 *                      it) and the session goes on; the registers go back at its end as usual.
 *                      The thread in its new image is told by its task key: execve under
 *                      REPLACE needs one (a syscall consumer's task locator), and is refused
 *                      with PANDA_INJECT_EARCH at a boundary without one (LoongArch has none).
 *                      On MIPS, whose ASIDs are per CPU, the new image is told by the token
 *                      missing from the marker register (exec clears the registers).
 * sigreturn and rt_sigreturn are refused under REPLACE too (PANDA_INJECT_ENORETURN): they load
 * every register from a signal frame at the stack pointer, and the injected call runs on the
 * thread's own stack, where no frame is (a bad one gets the thread a SIGSEGV); a host that wants
 * the thread elsewhere sets its registers itself. fork-like calls stay PANDA_INJECT_EFORK, and
 * a call that returns, or a number the kernel may read as two different calls, is refused with
 * PANDA_INJECT_EINVAL. A refusal ends the session with the registers back. Without REPLACE
 * nothing changes: these calls are refused with PANDA_INJECT_ENORETURN. Record/replay rules are
 * the same as for any session.
 *
 * Holding a task at its own system-call entry (panda_inject_hold). From the consumer's entry
 * callback (syscalls2's, pandare2's) the task's call is held: it does not enter the kernel now,
 * and the task stays at its trap instruction, where the session runs at once (step.held is 1,
 * step.call the held call). The session ends with a verdict for the held call (next()'s DONE):
 *   PANDA_INJECT_RESUME   (the default) the registers go back, with the arguments set in
 *                         step.args (step.set_args: bit i for argument i) in place; the task
 *                         executes its trap again, and that entry is delivered flagged
 *                         PANDA_SYSCALL_RESUMED (so is its entry again when the kernel restarts
 *                         it). Its return is that call's, as usual.
 *   PANDA_INJECT_SKIP     the registers go back, the call is not made: the task continues
 *                         after its trap with step.ret_value (-errno on failure) as the call's
 *                         value, in the ABI's registers (MIPS a3, PowerPC CR0.SO). No return is
 *                         delivered for it.
 * HyDE's "finish with the task's own call" is an injected call with the held call's number and
 * arguments whose value is then the SKIP value. A session that does not end with DONE (failed,
 * cancelled, timed out, abandoned) resumes the call as it was. A signal that arrives during
 * the hold is delivered before the session runs (the task is at its trap in user mode): its
 * handler runs, and the session runs when the task is back at the trap. A task killed during
 * the hold ends the session at its deadline (ETIMEDOUT). Only entries from translated trap
 * sites are held: AArch32 SVC and x86 INT 0x80 are refused with PANDA_INJECT_ENOTHERE.
 *
 (a recording would not
 * hold the calls; see docs/design/rr-guest-mutation-api.md), under KVM, on targets without an
 * injector. Starting a recording is refused while any thread is inside an injected call or a
 * session is choosing one. On a MIPS machine with several CPUs an address-space target is
 * refused (PANDA_INJECT_EINVAL): ASIDs are allocated per CPU there.
 * Sessions queued when a recording starts are cancelled with PANDA_INJECT_ERECORD.
 */
#include <stddef.h>
#include <stdint.h>
#include <stdbool.h>

#ifdef __cplusplus
extern "C" {
#endif

struct CPUState;

typedef enum PandaInjectStatus {
    PANDA_INJECT_OK = 0,
    PANDA_INJECT_QUEUED = 1,        /* submit: accepted; done() runs later */
    PANDA_INJECT_EXITED = 2,        /* REPLACE: exit or exit_group went out; the thread is gone */
    PANDA_INJECT_EXECED = 3,        /* REPLACE: execve(at) succeeded; the thread runs a new image */
    PANDA_INJECT_ETIMEDOUT = -2,    /* the target did not run in user mode in time */
    PANDA_INJECT_ECANCELED = -3,    /* cancelled, or a snapshot load, reset or shutdown came first */
    PANDA_INJECT_ERECORD = -4,      /* refused: record/replay is active */
    PANDA_INJECT_EACCEL = -5,       /* refused: the accelerator has no safe point (KVM) */
    PANDA_INJECT_EARCH = -6,        /* refused: no injector for this target or task */
    PANDA_INJECT_EINVAL = -7,       /* refused: no next(), bad target */
    PANDA_INJECT_EBUSY = -8,        /* refused: too many sessions outstanding */
    PANDA_INJECT_EABANDONED = -9,   /* the thread came back elsewhere (longjmp, rseq) */
    PANDA_INJECT_EFAILED = -10,     /* next() returned PANDA_INJECT_FAIL */
    PANDA_INJECT_EFORK = -11,       /* next() gave fork, vfork, clone or clone3 */
    PANDA_INJECT_ENORETURN = -12,   /* next() gave exit, exit_group, execve(at) or sigreturn
                                     * without REPLACE, or sigreturn with it */
    PANDA_INJECT_ENOTHERE = -13,    /* panda_inject_hold() outside an entry it can hold */
    PANDA_INJECT_ERESUMED = -14,    /* panda_inject_hold() at a held call made after its hold */
} PandaInjectStatus;

#define PANDA_INJECT_MAX_OUTSTANDING 256

/* The task's system-call ABI at the boundary: which numbers and argument registers apply */
typedef enum PandaInjectAbi {
    PANDA_INJECT_ABI_X86_64,        /* SYSCALL, asm/unistd_64.h */
    PANDA_INJECT_ABI_I386,          /* INT 0x80, asm/unistd_32.h (i386, x86_64 compat tasks) */
    PANDA_INJECT_ABI_AARCH64,       /* SVC, asm-generic */
    PANDA_INJECT_ABI_ARM_EABI,      /* SVC 0 with r7 (arm, aarch64 compat tasks) */
    PANDA_INJECT_ABI_RISCV64,       /* ECALL, asm-generic */
    PANDA_INJECT_ABI_MIPS_O32,      /* SYSCALL, 4000+; arguments 5 and 6 on the user stack */
    PANDA_INJECT_ABI_MIPS_N64,      /* SYSCALL, 5000+ (any task of a 64-bit kernel) */
    PANDA_INJECT_ABI_PPC,           /* sc, 32-bit */
    PANDA_INJECT_ABI_PPC64,         /* sc, 64-bit tasks */
    PANDA_INJECT_ABI_LOONGARCH64,   /* SYSCALL, asm-generic */
    PANDA_INJECT_ABI_COUNT
} PandaInjectAbi;

enum {
    PANDA_INJECT_TARGET_ASID,
    PANDA_INJECT_TARGET_TASK,
};

typedef struct PandaInjectCall {
    int64_t nr;
    uint64_t args[6];
    int32_t nargs;                  /* arguments used, or -1 if unknown (all six are set) */
} PandaInjectCall;

typedef struct PandaInjectStep {
    uint64_t id;
    int32_t abi;                    /* PandaInjectAbi */
    uint32_t calls;                 /* injected calls that returned since the thread's registers
                                     * were saved (0: a start, or a start again after AGAIN) */
    int64_t ret;                    /* with calls > 0: the last one's value, -errno on failure */
    uint64_t touch;                 /* AGAIN: a user address the thread accesses (and may fault
                                     * on) once its registers are back, or -1 (the default) */
    int32_t touch_write;            /* that access is a write */
    /* a held entry (panda_inject_hold) */
    int32_t held;                   /* 1 in a held session */
    int32_t verdict;                /* DONE: PANDA_INJECT_RESUME (0, the default) or _SKIP */
    PandaInjectCall call;           /* the held call (nargs -1) */
    int64_t ret_value;              /* SKIP: its value, -errno on failure */
    uint32_t set_args;              /* RESUME: bit i, args[i] replaces its argument i */
    uint64_t args[6];
} PandaInjectStep;

/* PandaInjectStep.verdict */
enum {
    PANDA_INJECT_RESUME,
    PANDA_INJECT_SKIP,
};

/* next()'s answers */
enum {
    PANDA_INJECT_DONE,              /* finished: the registers go back, done(OK) */
    PANDA_INJECT_CALL,              /* inject *call */
    PANDA_INJECT_AGAIN,             /* not now: the registers go back, and the session waits for
                                     * a later boundary of its target (calls stays as it is) */
    PANDA_INJECT_FAIL,              /* give up: the registers go back, done(EFAILED) */
    PANDA_INJECT_REPLACE,           /* inject *call as the thread's last act, replacing its
                                     * continuation: exit, exit_group, execve or execveat only.
                                     * The registers are not put back (see above). */
};

/*
 * On the vCPU's thread, at a user-mode boundary of the target, with the task current and its
 * registers saved; the engine's injection lock is not held (next() may submit or cancel). The
 * guest's registers are the injected call's (after the first call): read the task's own state
 * before submitting. *call is zeroed, nargs -1.
 */
typedef int (*panda_inject_next_fn)(void *opaque, struct CPUState *cpu, PandaInjectStep *step,
                                    PandaInjectCall *call);
/* Exactly once per accepted session: on the vCPU thread after the registers went back (or,
 * under REPLACE, were dropped), on the thread that cancelled it, or on the main loop's thread
 * when a deadline passes or a thread is taken as gone. */
typedef void (*panda_inject_done_fn)(void *opaque, uint64_t id, int status);

/*
 * Queue a session for @target (PANDA_INJECT_TARGET_*). @timeout_ns: guest (virtual clock)
 * nanoseconds until it has to have finished, 0 for the default (5 s), UINT64_MAX for none (a
 * thread inside one of its calls is still taken as gone after the orphan time, above).
 * Returns PANDA_INJECT_QUEUED and sets *@id, or a refusal (done() never runs). Any thread.
 */
int panda_inject_submit(int target_kind, uint64_t target, uint64_t timeout_ns,
                        panda_inject_next_fn next, panda_inject_done_fn done, void *opaque,
                        uint64_t *id);

/*
 * From a system-call entry callback of the consumer (on its vCPU's thread), hold the task at the
 * call being delivered and run a session there (see above). @timeout_ns as for submit. Returns
 * PANDA_INJECT_QUEUED and sets *@id, or a refusal (done() never runs; the call goes on):
 * ENOTHERE outside an entry callback or at an entry that cannot be held, ERESUMED at a held call
 * made after its hold, EBUSY when this entry is held already, or submit's.
 */
int panda_inject_hold(struct CPUState *cpu, uint64_t timeout_ns, panda_inject_next_fn next,
                      panda_inject_done_fn done, void *opaque, uint64_t *id);

/* In a system-call entry callback: 1 if the call could be held, 2 if it is a held call made
 * after its hold (PANDA_SYSCALL_RESUMED), 0 otherwise (not in one, or a site that can't hold) */
int panda_inject_entry_state(void);

/* Cancel a session: true if it was found. One whose thread is inside a call ends when the
 * thread is back and its registers are (or at the session's deadline, if the thread isn't back
 * by then: the registers go back whenever it is); done(ECANCELED). */
bool panda_inject_cancel(uint64_t id);

/* Whether this thread may wait for a session to complete: not a vCPU thread and not holding
 * the main loop's lock (the session needs both to run) */
bool panda_inject_can_wait(void);

/* The ABI an injection would use for the task on @cpu now (a vCPU callback in user mode or
 * at a system-call entry), or -1 */
int panda_inject_abi(struct CPUState *cpu);

const char *panda_inject_strerror(int status);

typedef struct PandaInjectStats {
    uint64_t submitted;
    uint64_t calls;                 /* system calls injected (restarts not counted) */
    uint64_t restarts;              /* injected calls the kernel restarted */
    uint64_t completed;
    uint64_t abandoned;             /* threads that came back elsewhere, without the token */
    uint64_t stale;                 /* of those, the ones back at the call's own return address
                                     * and stack pointer: a restore there would have been wrong */
    uint64_t overframes;            /* boundaries of a thread running a handler over a call */
    uint64_t leaked;                /* threads that never came back: their registers dropped */
    uint64_t held;                  /* threads inside an injected call now */
    uint64_t queued;                /* sessions waiting now */
    uint64_t replaced;              /* threads that exited, or exec'd, under REPLACE */
    uint64_t holds;                 /* calls held at their entry (panda_inject_hold) */
    uint64_t skipped;               /* of those, the ones a session skipped */
    uint64_t resumed;               /* entries delivered RESUMED */
} PandaInjectStats;

void panda_inject_stats(PandaInjectStats *out);

#ifdef __cplusplus
}
#endif
#endif
