/*
 * System calls an injection session must not make: fork, vfork, clone and clone3 return twice,
 * and the child would come back to user mode with the injected registers, the token and the
 * same return address, into a session it is not in. By number, per ABI (PandaInjectAbi); no
 * other engine state, so that tests/static/inject_forks.py compiles it alone.
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */
#ifndef PANDA_INJECT_FORKS_H
#define PANDA_INJECT_FORKS_H

#include <stdbool.h>
#include <stdint.h>
#include "panda/inject.h"

static inline bool inj_call_forks(int abi, int64_t nr)
{
    switch (abi) {
    case PANDA_INJECT_ABI_X86_64:       /* clone, fork, vfork, clone3 */
        return nr == 56 || nr == 57 || nr == 58 || nr == 435;
    case PANDA_INJECT_ABI_I386:         /* fork, clone, vfork, clone3 */
    case PANDA_INJECT_ABI_ARM_EABI:
        return nr == 2 || nr == 120 || nr == 190 || nr == 435;
    case PANDA_INJECT_ABI_PPC:          /* fork, clone, vfork, clone3 */
    case PANDA_INJECT_ABI_PPC64:
        return nr == 2 || nr == 120 || nr == 189 || nr == 435;
    case PANDA_INJECT_ABI_AARCH64:      /* asm-generic: clone, clone3 */
    case PANDA_INJECT_ABI_RISCV64:
    case PANDA_INJECT_ABI_LOONGARCH64:
        return nr == 220 || nr == 435;
    case PANDA_INJECT_ABI_MIPS_O32:     /* fork, clone, clone3 */
        return nr == 4002 || nr == 4120 || nr == 4435;
    case PANDA_INJECT_ABI_MIPS_N64:     /* clone, fork, clone3 */
        return nr == 5055 || nr == 5056 || nr == 5435;
    }
    return false;
}

#endif
