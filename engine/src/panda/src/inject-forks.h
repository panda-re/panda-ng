/*
 * System calls an injection session must not make, by number per ABI (PandaInjectAbi):
 *   PANDA_INJECT_EFORK      fork, vfork, clone and clone3 return twice: the child would come back
 *                           to user mode with the injected registers, the token and the same
 *                           return address, into a session it is not in. MIPS o32's indirect
 *                           syscall (4000) could be any of them.
 *   PANDA_INJECT_ENORETURN  exit, exit_group, execve and execveat never return to the call;
 *                           sigreturn and rt_sigreturn load the registers from a frame on the
 *                           stack.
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

static inline int inj_refused_in(int tbl, uint64_t n)
{
    switch (tbl) {
    case INJ_TBL_X86_64:    /* clone fork vfork clone3 | execve exit exit_group execveat rt_sigreturn */
        return INJ_IN(56, 57, 58, 435) ? PANDA_INJECT_EFORK :
               INJ_IN(59, 60, 231, 322, 15) ? PANDA_INJECT_ENORETURN : 0;
    case INJ_TBL_X32:       /* x86_64's common numbers, and x32's own execve execveat rt_sigreturn */
        return INJ_IN(56, 57, 58, 435) ? PANDA_INJECT_EFORK :
               INJ_IN(59, 60, 231, 322, 15, 513, 520, 545) ? PANDA_INJECT_ENORETURN : 0;
    case INJ_TBL_I386:      /* fork clone vfork clone3 | exit execve sigreturn rt_sigreturn exit_group execveat */
        return INJ_IN(2, 120, 190, 435) ? PANDA_INJECT_EFORK :
               INJ_IN(1, 11, 119, 173, 252, 358) ? PANDA_INJECT_ENORETURN : 0;
    case INJ_TBL_ARM:
        return INJ_IN(2, 120, 190, 435) ? PANDA_INJECT_EFORK :
               INJ_IN(1, 11, 119, 173, 248, 387) ? PANDA_INJECT_ENORETURN : 0;
    case INJ_TBL_PPC:
        return INJ_IN(2, 120, 189, 435) ? PANDA_INJECT_EFORK :
               INJ_IN(1, 11, 119, 172, 234, 362) ? PANDA_INJECT_ENORETURN : 0;
    case INJ_TBL_GENERIC:   /* clone clone3 | exit exit_group execve execveat rt_sigreturn */
        return INJ_IN(220, 435) ? PANDA_INJECT_EFORK :
               INJ_IN(93, 94, 221, 281, 139) ? PANDA_INJECT_ENORETURN : 0;
    case INJ_TBL_O32:       /* syscall fork clone clone3 | exit execve sigreturn rt_sigreturn ... */
        return INJ_IN(4000, 4002, 4120, 4435) ? PANDA_INJECT_EFORK :
               INJ_IN(4001, 4011, 4119, 4193, 4246, 4356) ? PANDA_INJECT_ENORETURN : 0;
    case INJ_TBL_N64:       /* clone fork clone3 | execve exit exit_group rt_sigreturn execveat */
        return INJ_IN(5055, 5056, 5435) ? PANDA_INJECT_EFORK :
               INJ_IN(5057, 5058, 5205, 5211, 5316) ? PANDA_INJECT_ENORETURN : 0;
    case INJ_TBL_N32:
        return INJ_IN(6055, 6056, 6435) ? PANDA_INJECT_EFORK :
               INJ_IN(6057, 6058, 6205, 6211, 6320) ? PANDA_INJECT_ENORETURN : 0;
    }
    return 0;
}

/* 0, or the status refusing @nr for @abi (EFORK before ENORETURN) */
static inline int inj_call_refused(int abi, int64_t nr)
{
    uint64_t cand[3] = { (uint64_t)nr, (uint32_t)nr, (uint32_t)nr };
    int tbls[3] = { -1, -1, -1 };
    int worst = 0;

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
            int r = inj_refused_in(tbls[t], cand[c]);
            if (r == PANDA_INJECT_EFORK) {
                return r;
            }
            if (r) {
                worst = r;
            }
        }
    }
    return worst;
}

#endif
