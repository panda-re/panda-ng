/*
 * System calls an injection session must not make, by number per ABI (PandaInjectAbi):
 *   PANDA_INJECT_EFORK      fork, vfork, clone and clone3 return twice: the child would come back
 *                           to user mode with the injected registers, the token and the same
 *                           return address, into a session it is not in. MIPS o32's indirect
 *                           syscall (4000) could be any of them.
 *   PANDA_INJECT_ENORETURN  exit, exit_group, execve and execveat never return to the call;
 *                           sigreturn and rt_sigreturn load the registers from a frame on the
 *                           stack. Under PANDA_INJECT_REPLACE (inj_call_replace) exit,
 *                           exit_group, execve and execveat are allowed; sigreturn and
 *                           rt_sigreturn never are.
 * The number is checked as the kernel decodes it: truncated to 32 bits where the kernel takes an
 * int or a 32-bit register (x86_64, i386, arm64 and every 32-bit ABI), with x86_64's x32 bit
 * stripped, and on 64-bit MIPS in each ABI's range (the kernel dispatches by range). Every
 * candidate is checked, so a number with upper bits set is refused if any reading of it is.
 * No other engine state, so that tests/static/inject_forks.py compiles it alone.
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */
#ifndef PANDA_INJECT_FORKS_H
#define PANDA_INJECT_FORKS_H

#include <stdbool.h>
#include <stdint.h>
#include "panda/inject.h"

/* The number tables a kernel may decode a number with */
enum {
    INJ_TBL_X86_64, INJ_TBL_X32, INJ_TBL_I386, INJ_TBL_ARM, INJ_TBL_PPC, INJ_TBL_GENERIC,
    INJ_TBL_O32, INJ_TBL_N64, INJ_TBL_N32,
};

/* What a number is, as bits: a candidate reading of a number may be any of them */
enum {
    INJ_K_FORK = 1,             /* fork, vfork, clone, clone3, o32 syscall */
    INJ_K_EXIT = 2,             /* exit: the thread ends */
    INJ_K_EXIT_GROUP = 4,       /* exit_group: the process ends */
    INJ_K_EXEC = 8,             /* execve, execveat: a new image, or an error back at the call */
    INJ_K_SIGRET = 16,          /* sigreturn, rt_sigreturn */
};
#define INJ_K_NORETURN (INJ_K_EXIT | INJ_K_EXIT_GROUP | INJ_K_EXEC | INJ_K_SIGRET)

#define INJ_IN(...) inj_in(n, (const uint64_t[]){ __VA_ARGS__ }, \
                           sizeof((const uint64_t[]){ __VA_ARGS__ }) / sizeof(uint64_t))

static inline bool inj_in(uint64_t n, const uint64_t *v, unsigned count)
{
    for (unsigned i = 0; i < count; i++) {
        if (v[i] == n) {
            return true;
        }
    }
    return false;
}

/* Each table's numbers: fork-like; exit; exit_group; execve and execveat; the sigreturns */
#define INJ_KIND(f, e, g, x, r) \
    (INJ_IN f ? INJ_K_FORK : INJ_IN e ? INJ_K_EXIT : INJ_IN g ? INJ_K_EXIT_GROUP : \
     INJ_IN x ? INJ_K_EXEC : INJ_IN r ? INJ_K_SIGRET : 0)

static inline int inj_kind_in(int tbl, uint64_t n)
{
    switch (tbl) {
    case INJ_TBL_X86_64:
        return INJ_KIND((56, 57, 58, 435), (60), (231), (59, 322), (15));
    case INJ_TBL_X32:       /* x86_64's common numbers, and x32's own execve execveat rt_sigreturn */
        return INJ_KIND((56, 57, 58, 435), (60), (231), (59, 322, 520, 545), (15, 513));
    case INJ_TBL_I386:
        return INJ_KIND((2, 120, 190, 435), (1), (252), (11, 358), (119, 173));
    case INJ_TBL_ARM:
        return INJ_KIND((2, 120, 190, 435), (1), (248), (11, 387), (119, 173));
    case INJ_TBL_PPC:
        return INJ_KIND((2, 120, 189, 435), (1), (234), (11, 362), (119, 172));
    case INJ_TBL_GENERIC:
        return INJ_KIND((220, 435), (93), (94), (221, 281), (139));
    case INJ_TBL_O32:
        return INJ_KIND((4000, 4002, 4120, 4435), (4001), (4246), (4011, 4356), (4119, 4193));
    case INJ_TBL_N64:
        return INJ_KIND((5055, 5056, 5435), (5058), (5205), (5057, 5316), (5211));
    case INJ_TBL_N32:
        return INJ_KIND((6055, 6056, 6435), (6058), (6205), (6057, 6320), (6211));
    }
    return 0;
}

/* The INJ_K_* bits of every reading of @nr the kernel may make for @abi */
static inline int inj_call_kinds(int abi, int64_t nr)
{
    uint64_t cand[3] = { (uint64_t)nr, (uint32_t)nr, (uint32_t)nr };
    int tbls[3] = { -1, -1, -1 };
    int kinds = 0;

    switch (abi) {
    case PANDA_INJECT_ABI_X86_64:
        tbls[0] = INJ_TBL_X86_64;
        cand[2] = (uint32_t)nr & ~UINT64_C(0x40000000);     /* __X32_SYSCALL_BIT */
        tbls[1] = INJ_TBL_X32;
        break;
    case PANDA_INJECT_ABI_I386:
        tbls[0] = INJ_TBL_I386;
        break;
    case PANDA_INJECT_ABI_ARM_EABI:
        tbls[0] = INJ_TBL_ARM;
        break;
    case PANDA_INJECT_ABI_PPC:
    case PANDA_INJECT_ABI_PPC64:
        tbls[0] = INJ_TBL_PPC;
        break;
    case PANDA_INJECT_ABI_AARCH64:
    case PANDA_INJECT_ABI_RISCV64:
    case PANDA_INJECT_ABI_RISCV32:
    case PANDA_INJECT_ABI_LOONGARCH64:
        tbls[0] = INJ_TBL_GENERIC;
        break;
    case PANDA_INJECT_ABI_MIPS_O32:
        tbls[0] = INJ_TBL_O32;
        break;
    case PANDA_INJECT_ABI_MIPS_N64:     /* a 64-bit kernel: o32, n64 and n32 by range */
        tbls[0] = INJ_TBL_N64;
        tbls[1] = INJ_TBL_N32;
        tbls[2] = INJ_TBL_O32;
        break;
    }
    for (int t = 0; t < 3; t++) {
        if (tbls[t] < 0) {
            continue;
        }
        for (int c = 0; c < 3; c++) {
            kinds |= inj_kind_in(tbls[t], cand[c]);
        }
    }
    return kinds;
}

/* 0, or the status refusing @nr for @abi as a call that returns (EFORK before ENORETURN) */
static inline int inj_call_refused(int abi, int64_t nr)
{
    int k = inj_call_kinds(abi, nr);

    return k & INJ_K_FORK ? PANDA_INJECT_EFORK : k & INJ_K_NORETURN ? PANDA_INJECT_ENORETURN : 0;
}

/*
 * @nr as a replacement of the thread's continuation (PANDA_INJECT_REPLACE): INJ_K_EXIT,
 * INJ_K_EXIT_GROUP or INJ_K_EXEC, or the status refusing it: EFORK for a fork-like reading,
 * ENORETURN for a sigreturn, EINVAL for a call that returns or a number read as two of them.
 */
static inline int inj_call_replace(int abi, int64_t nr)
{
    int k = inj_call_kinds(abi, nr);

    if (k & INJ_K_FORK) {
        return PANDA_INJECT_EFORK;
    }
    if (k & INJ_K_SIGRET) {
        return PANDA_INJECT_ENORETURN;
    }
    if (k != INJ_K_EXIT && k != INJ_K_EXIT_GROUP && k != INJ_K_EXEC) {
        return PANDA_INJECT_EINVAL;
    }
    return k;
}

#endif
