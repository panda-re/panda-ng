/* PANDABEGINCOMMENT
 *
 * Authors:
 *  Tim Leek               tleek@ll.mit.edu
 *  Ryan Whelan            rwhelan@ll.mit.edu
 *  Joshua Hodosh          josh.hodosh@ll.mit.edu
 *  Michael Zhivich        mzhivich@ll.mit.edu
 *  Brendan Dolan-Gavitt   brendandg@gatech.edu
 *  Luke Craig             luke.craig@ll.mit.edu
 *
 * This work is licensed under the terms of the GNU GPL, version 2.
 * See the COPYING file in the top-level directory.
 *
PANDAENDCOMMENT */
#define __STDC_FORMAT_MACROS

#include "panda.h"
#include "panda/syscall-pair.h"

#include <cstdio>
#include <cstdlib>
#include <cassert>
#include <functional>
#include <string>
#include <algorithm>
#include <memory>
#include <vector>
#include <iostream>
#include <limits>
#include <atomic>
#include <mutex>
#include <map>

#include "syscalls2.h"
#include "syscalls2_info.h"
#include "sc2_compat.h"

/*
 * syscall_ctx_t.asid: the running task's identifier, panda_current_task_id (panda/task-locator.h):
 * the task locator's current task where it has one (linux_task on MIPS: the task's thread_info,
 * from kernelsp[cpu], where the hardware ASID is not a process identity), else the ASID. Read
 * when needed, at no cost per block.
 */
target_ulong syscalls_get_id(CPUState *cpu){
    return (target_ulong)panda_current_task_id(cpu);
}

#if SYSCALLS2_ENGINE
syscalls2_vcpu_t syscalls2_vcpus[SYSCALLS2_VCPUS];
#endif

#if SYSCALLS2_ENGINE
static inline const PandaSyscallCall *sc2_current(CPUState *cpu, uint32_t *flags);
static uint64_t sc2_slow_word(CPUState *cpu, unsigned i);
static bool sc2_asid_kept(unsigned abi, int64_t no);
#endif

extern "C" {
bool init_plugin(void *);
void uninit_plugin(void *);
void registerExecPreCallback(void (*callback)(CPUState*, target_ulong));

// The callback types, the API calls
#include "syscalls_ext_typedefs.h"
#include "syscalls2_int_fns.h"

// The exported PPP functions (sc2_tables.h)
#include "generated/syscall_ppp_boilerplate_enter.cpp"
#include "generated/syscall_ppp_boilerplate_return.cpp"
}

// Forward declarations
int32_t get_s32_generic(CPUState *cpu,  syscall_ctx *ctx, uint32_t argnum);
int64_t get_s64_generic(CPUState *cpu,  syscall_ctx *ctx, uint32_t argnum);
int32_t get_return_s32_generic(CPUState *cpu,  syscall_ctx *ctx, uint32_t argnum);
int64_t get_return_s64_generic(CPUState *cpu,  syscall_ctx *ctx, uint32_t argnum);
target_long get_return_val_x86(CPUState *cpu);
target_long get_return_val_x64(CPUState *cpu);
target_long get_return_val_arm(CPUState *cpu);
target_long get_return_val_mips(CPUState *cpu);
target_long get_return_val_ppc(CPUState *cpu);
uint64_t get_64_linux_x86(CPUState *cpu, syscall_ctx *ctx, uint32_t argnum);
uint64_t get_64_linux_x64(CPUState *cpu, syscall_ctx *ctx, uint32_t argnum);
uint64_t get_64_linux_arm(CPUState *cpu, syscall_ctx *ctx, uint32_t argnum);
uint64_t get_64_linux_mips(CPUState *cpu, syscall_ctx *ctx, uint32_t argnum);
uint64_t get_64_linux_riscv(CPUState *cpu, syscall_ctx *ctx, uint32_t argnum);
uint64_t get_64_linux_ppc(CPUState *cpu, syscall_ctx *ctx, uint32_t argnum);
uint32_t get_32_linux_x86(CPUState *cpu, syscall_ctx *ctx, uint32_t argnum);
uint32_t get_32_linux_x64(CPUState *cpu, syscall_ctx *ctx, uint32_t argnum);
uint32_t get_32_linux_arm(CPUState *cpu, syscall_ctx *ctx, uint32_t argnum);
uint32_t get_32_linux_mips(CPUState *cpu, syscall_ctx *ctx, uint32_t argnum);
uint32_t get_32_linux_riscv(CPUState *cpu, syscall_ctx *ctx, uint32_t argnum);
uint32_t get_32_linux_ppc(CPUState *cpu, syscall_ctx *ctx, uint32_t argnum);
target_ulong calc_retaddr_linux_x86(CPUState *cpu, target_ulong pc);
target_ulong calc_retaddr_linux_x86_int80(CPUState *cpu, target_ulong pc);
target_ulong calc_retaddr_linux_x64(CPUState *cpu, target_ulong pc);
target_ulong calc_retaddr_linux_arm(CPUState *cpu, target_ulong pc);
target_ulong calc_retaddr_linux_mips(CPUState *cpu, target_ulong pc); // TODO
target_ulong calc_retaddr_linux_riscv(CPUState *cpu, target_ulong pc);
target_long get_return_val_riscv(CPUState *cpu);
target_ulong calc_retaddr_linux_loongarch(CPUState *cpu, target_ulong pc);
target_long get_return_val_loongarch(CPUState *cpu);
uint64_t get_64_linux_loongarch(CPUState *cpu, syscall_ctx *ctx, uint32_t argnum);
uint32_t get_32_linux_loongarch(CPUState *cpu, syscall_ctx *ctx, uint32_t argnum);
target_ulong calc_retaddr_linux_ppc(CPUState *cpu, target_ulong pc);


Profile profiles[PROFILE_LAST] = {
    { /* PROFILE_LINUX_X86 */
        .table = &sc2_table_linux_x86,
        .get_return_val = get_return_val_x86,
        .calc_retaddr = calc_retaddr_linux_x86,
        .get_32 = get_32_linux_x86,
        .get_s32 = get_s32_generic,
        .get_64 = get_64_linux_x86,
        .get_s64 = get_s64_generic,
        .get_return_32 = get_32_linux_x86,
        .get_return_s32 = get_return_s32_generic,
        .get_return_64 = get_64_linux_x86,
        .get_return_s64 = get_return_s64_generic,
    },
    { /* PROFILE_LINUX_X86_INT80 */
        .table = &sc2_table_linux_x86,
        .get_return_val = get_return_val_x86,
        .calc_retaddr = calc_retaddr_linux_x86_int80,
        .get_32 = get_32_linux_x86,
        .get_s32 = get_s32_generic,
        .get_64 = get_64_linux_x86,
        .get_s64 = get_s64_generic,
        .get_return_32 = get_32_linux_x86,
        .get_return_s32 = get_return_s32_generic,
        .get_return_64 = get_64_linux_x86,
        .get_return_s64 = get_return_s64_generic,
    },
    { /* PROFILE_LINUX_ARM */
        .table = &sc2_table_linux_arm,
        .get_return_val = get_return_val_arm,
        .calc_retaddr = calc_retaddr_linux_arm,
        .get_32 = get_32_linux_arm,
        .get_s32 = get_s32_generic,
        .get_64 = get_64_linux_arm,
        .get_s64 = get_s64_generic,
        .get_return_32 = get_32_linux_arm,
        .get_return_s32 = get_return_s32_generic,
        .get_return_64 = get_64_linux_arm,
        .get_return_s64 = get_return_s64_generic,
    },
    {   /* PROFILE_LINUX_AARCH64 */
        .table = &sc2_table_linux_arm64,
        .get_return_val = get_return_val_arm,
        .calc_retaddr = calc_retaddr_linux_arm,
        .get_32 = get_32_linux_arm,
        .get_s32 = get_s32_generic,
        .get_64 = get_64_linux_arm,
        .get_s64 = get_s64_generic,
        .get_return_32 = get_32_linux_arm,
        .get_return_s32 = get_return_s32_generic,
        .get_return_64 = get_64_linux_arm,
        .get_return_s64 = get_return_s64_generic,
    },
    {   /* Linux MIPS32 */
        .table = &sc2_table_linux_mips,
        .get_return_val = get_return_val_mips,
        .calc_retaddr = calc_retaddr_linux_mips,
        .get_32 = get_32_linux_mips,
        .get_s32 = get_s32_generic,
        .get_64 = get_64_linux_mips,
        .get_s64 = get_s64_generic,
        .get_return_32 = get_32_linux_mips,
        .get_return_s32 = get_return_s32_generic,
        .get_return_64 = get_64_linux_mips,
        .get_return_s64 = get_return_s64_generic,
    },
    {   /* Linux MIPS64N32: identical to MIPS64 */
        .table = &sc2_table_linux_mips64n32,
        .get_return_val = get_return_val_mips,
        .calc_retaddr = calc_retaddr_linux_mips,
        .get_32 = get_32_linux_mips,
        .get_s32 = get_s32_generic,
        .get_64 = get_64_linux_mips,
        .get_s64 = get_s64_generic,
        .get_return_32 = get_32_linux_mips,
        .get_return_s32 = get_return_s32_generic,
        .get_return_64 = get_64_linux_mips,
        .get_return_s64 = get_return_s64_generic,
    },
    {   /* Linux MIPS64 */
        .table = &sc2_table_linux_mips64,
        .get_return_val = get_return_val_mips,
        .calc_retaddr = calc_retaddr_linux_mips,
        .get_32 = get_32_linux_mips,
        .get_s32 = get_s32_generic,
        .get_64 = get_64_linux_mips,
        .get_s64 = get_s64_generic,
        .get_return_32 = get_32_linux_mips,
        .get_return_s32 = get_return_s32_generic,
        .get_return_64 = get_64_linux_mips,
        .get_return_s64 = get_return_s64_generic,
    },
    {}, {}, {}, {}, {},     /* 7 to 11: reserved (ProfileType) */
    {   /* PROFILE_LINUX_X64 */
        .table = &sc2_table_linux_x64,
        .get_return_val = get_return_val_x86,
        .calc_retaddr = calc_retaddr_linux_x64,
        .get_32 = get_32_linux_x64,
        .get_s32 = get_s32_generic,
        .get_64 = get_64_linux_x64,
        .get_s64 = get_s64_generic,
        .get_return_32 = get_32_linux_x64,
        .get_return_s32 = get_return_s32_generic,
        .get_return_64 = get_64_linux_x64,
        .get_return_s64 = get_return_s64_generic,
    },
    {},                     /* 13: reserved */
    {   /* PROFILE_LINUX_RISCV64 */
        .table = &sc2_table_linux_riscv64,
        .get_return_val = get_return_val_riscv,
        .calc_retaddr = calc_retaddr_linux_riscv,
        .get_32 = get_32_linux_riscv,
        .get_s32 = get_s32_generic,
        .get_64 = get_64_linux_riscv,
        .get_s64 = get_s64_generic,
        .get_return_32 = get_32_linux_riscv,
        .get_return_s32 = get_return_s32_generic,
        .get_return_64 = get_64_linux_riscv,
        .get_return_s64 = get_return_s64_generic,
    },
    {   /* PROFILE_LINUX_PPC */
        .table = &sc2_table_linux_ppc,
        .get_return_val = get_return_val_ppc,
        .calc_retaddr = calc_retaddr_linux_ppc,
        .get_32 = get_32_linux_ppc,
        .get_s32 = get_s32_generic,
        .get_64 = get_64_linux_ppc,
        .get_s64 = get_s64_generic,
        .get_return_32 = get_32_linux_ppc,
        .get_return_s32 = get_return_s32_generic,
        .get_return_64 = get_64_linux_ppc,
        .get_return_s64 = get_return_s64_generic,
    },
    {   /* PROFILE_LINUX_PPC64 */
        .table = &sc2_table_linux_ppc64,
        .get_return_val = get_return_val_ppc,
        .calc_retaddr = calc_retaddr_linux_ppc,
        .get_32 = get_32_linux_ppc,
        .get_s32 = get_s32_generic,
        .get_64 = get_64_linux_ppc,
        .get_s64 = get_s64_generic,
        .get_return_32 = get_32_linux_ppc,
        .get_return_s32 = get_return_s32_generic,
        .get_return_64 = get_64_linux_ppc,
        .get_return_s64 = get_return_s64_generic,
    },
    {   /* PROFILE_LINUX_LOONGARCH64 */
        .table = &sc2_table_linux_loongarch64,
        .get_return_val = get_return_val_loongarch,
        .calc_retaddr = calc_retaddr_linux_loongarch,
        .get_32 = get_32_linux_loongarch,
        .get_s32 = get_s32_generic,
        .get_64 = get_64_linux_loongarch,
        .get_s64 = get_s64_generic,
        .get_return_32 = get_32_linux_loongarch,
        .get_return_s32 = get_return_s32_generic,
        .get_return_64 = get_64_linux_loongarch,
        .get_return_s64 = get_return_s64_generic,
    },
    {   /* PROFILE_LINUX_RISCV32 */
        .table = &sc2_table_linux_riscv32,
        .get_return_val = get_return_val_riscv,
        .calc_retaddr = calc_retaddr_linux_riscv,
        .get_32 = get_32_linux_riscv,
        .get_s32 = get_s32_generic,
        .get_64 = get_64_linux_riscv,
        .get_s64 = get_s64_generic,
        .get_return_32 = get_32_linux_riscv,
        .get_return_s32 = get_return_s32_generic,
        .get_return_64 = get_64_linux_riscv,
        .get_return_s64 = get_return_s64_generic,
    }
};

static ProfileType default_profile;
bool load_info = false;

// Reinterpret the ulong as a long. Arch and host specific.
target_long get_return_val_x86(CPUState *cpu){
#if defined(TARGET_I386)
    // this should work for X86_64 as well, as PANDA uses R_EAX to access RAX
    // and target_ulong changes size based on the target
    CPUArchState *env = (CPUArchState*)panda_cpu_env(cpu);
    return static_cast<target_long>(env->regs[R_EAX]);
#endif
    return 0;
}

target_long get_return_val_x64(CPUState *cpu){
    return get_return_val_x86(cpu);
}

target_long get_return_val_arm(CPUState *cpu){
#if defined(TARGET_ARM)
    CPUArchState *env = (CPUArchState*)panda_cpu_env(cpu);
#if !defined(TARGET_AARCH64)
    // arm: reg[0]
    return static_cast<target_long>(env->regs[0]);
#else
    // aarch64: xregs[0]
    return static_cast<target_long>(env->xregs[0]);
#endif

#endif
    return 0;
}

target_long get_return_val_mips(CPUState *cpu){
#if defined(TARGET_MIPS)
    // Return values are in $v0, $v1 (regs 2 and 3 respectively)
    // $v0 only for almost all for Linux syscalls
    // $v1 returns 2nd file descriptor only for pipe(2) - we'll just ignore this edge case
    // See: https://www.linux-mips.org/wiki/Syscall
    CPUArchState *env = (CPUArchState*)panda_cpu_env(cpu);
    return static_cast<target_long>(env->active_tc.gpr[2]);
#endif
    return 0;
}

target_long get_return_val_riscv(CPUState *cpu){
#if defined(TARGET_RISCV)
    // a0
    CPUArchState *env = (CPUArchState*)panda_cpu_env(cpu);
    return static_cast<target_long>(env->gpr[10]);
#endif
    return 0;
}

target_long get_return_val_loongarch(CPUState *cpu){
#if defined(TARGET_LOONGARCH64)
    // a0 (r4)
    CPUArchState *env = (CPUArchState*)panda_cpu_env(cpu);
    return static_cast<target_long>(env->gpr[4]);
#endif
    return 0;
}

target_long get_return_val_ppc(CPUState *cpu){
#if defined(TARGET_PPC)
    CPUArchState *env = (CPUArchState*)panda_cpu_env(cpu);
    return static_cast<target_long>(env->gpr[3]); // r3 holds return value
#endif
    return 0;
}

target_ulong mask_retaddr_to_pc(target_ulong retaddr){
    target_ulong mask = std::numeric_limits<target_ulong>::max() -1;
    return retaddr & mask;
}

// Return address calculations
target_ulong calc_retaddr_linux_x86(CPUState* cpu, target_ulong pc) {
#if defined(TARGET_I386)
    // For Linux system calls using sysenter, we need to look on the stack.
    // https://reverseengineering.stackexchange.com/questions/2869/how-to-use-sysenter-under-linux
    target_ulong ret = 0x0;
    target_ulong ret_ptr =
        ((CPUX86State *)panda_cpu_env(cpu))->regs[R_ESP] + 0x0C;
    panda_virtual_memory_read(cpu, ret_ptr, (uint8_t *)&ret, sizeof(ret));
    // it's unclear why this sometimes fails on read
    if (ret == 0){
        return ret;
    } else {
        return pc + 2;
    }
#else
    // shouldn't happen
    assert (1==0);
#endif
}

target_ulong calc_retaddr_linux_x86_int80(CPUState* cpu, target_ulong pc) {
#if defined(TARGET_I386)
    return pc+2;
#else
    // shouldn't happen
    assert (1==0);
#endif
}

target_ulong calc_retaddr_linux_x64(CPUState* cpu, target_ulong pc) {
#if defined(TARGET_X86_64)
    // no reason to check because 0x0f 0x05 is the only way here
    // unsigned char buf[2] = {};
    // panda_virtual_memory_rw(cpu, pc, buf, 2, 0);
    // Check if the instruction is syscall (0F 05)
    // if ((0x0F == buf[0]) && (0x05 == buf[1])) {
        // syscall expects the return address to be in RCX, but sometimes RCX is
    	// still 0 at this point; so calculate the return address from the pc
    return pc  + 2;
    // }
    // shouldn't happen
    // else {
        // assert(1==0);
    // }
#else
    // shouldn't happen
    assert (1==0);
#endif
}

target_ulong calc_retaddr_linux_arm(CPUState* cpu, target_ulong pc) {
#if defined(TARGET_ARM)
    // Normal syscalls: return addr is stored in LR
    // Except that we haven't run the SWI instruction yet! LR is where libc will return to!
    //return mask_retaddr_to_pc(env->regs[14]);

    // Fork, exec

    // 32-bit and 64-bit ARM both have thumb field in CPUARMState
    uint8_t offset = 0;
    CPUArchState *env = (CPUArchState*)panda_cpu_env(cpu);
    bool in_thumb_mode = (env->thumb == 1);
    if(in_thumb_mode){
        offset = 2;
    } else {
        offset = 4; // Note: this is NOT 8 for AARCH64!
    }

#if defined(TARGET_AARCH64)
    //64-bit specific
    // if (!in_thumb_mode) {
    //     unsigned char buf[4] = {};
    //     panda_virtual_memory_rw(cpu, pc, buf, 4, 0);
    //     if (!((buf[0] == 0x01)  && (buf[1] == 0) && (buf[2] == 0) && (buf[3] == 0xd4))) {
    //         assert((1==0) && "Tried to calculate AARCH64 ret addr when instr was not a syscall!");
    //     }
    // }
#else
    // 32-bit specific
    // TODO: check syscall encoding here?
    // If so, check both EABI and OABI!

    if (in_thumb_mode) {
        unsigned char buf[2] = {};
        panda_virtual_memory_rw(cpu, pc, buf, 2, 0);
        if (!(buf[1] == 0xDF && buf[0] == 0)) {
            assert((1==0) && "Tried to calculate THUMB ret addr when instr was not a syscall!");
        }
    }
#endif

    return mask_retaddr_to_pc(pc + offset);
#else
    // shouldnt happen
    assert (1==0);
#endif
}

target_ulong calc_retaddr_linux_mips(CPUState* cpu, target_ulong pc) {
#if defined(TARGET_MIPS)
    // We use PC+4 to grab the instruction after the syscall
    // note we previously incorrectly thought we needed to use $EPC,
    // which is a special register for co-processor 0 to store the
    // PC to return to after exceptions. But then we tested it and
    // that was incorrect.
    return pc +  4;
#else
    // shouldnt happen
    assert (1==0);
#endif
}

target_ulong calc_retaddr_linux_riscv(CPUState* cpu, target_ulong pc) {
    // ecall is 4 bytes (no compressed form); sepc+4 is where the kernel returns
    return pc + 4;
}

target_ulong calc_retaddr_linux_loongarch(CPUState* cpu, target_ulong pc) {
    // syscall is 4 bytes; the kernel returns to ERA + 4
    return pc + 4;
}

target_ulong calc_retaddr_linux_ppc(CPUState* cpu, target_ulong pc) {
#if defined(TARGET_PPC)
    // We use PC+4 to grab the instruction after the syscall
    return pc + 4;
#else
    // shouldnt happen
    assert (1==0);
#endif
}

// Argument getting (at syscall entry)
uint32_t get_linux_x86_argnum(CPUState *cpu, syscall_ctx *ctx, uint32_t argnum) {
#if defined(TARGET_I386)
    CPUArchState *env = (CPUArchState*)panda_cpu_env(cpu);
#if SYSCALLS2_ENGINE
    const PandaSyscallCall *cur_call = sc2_current(cpu, nullptr);
    if (cur_call && ctx->profile == PROFILE_LINUX_X86 && argnum < 6) {
        // a vDSO entry: the engine read the arguments where the kernel does (argument 6 on
        // the stack; with syscall, argument 2 in ebp)
        return (uint32_t)cur_call->args[argnum];
    }
#endif
    switch (argnum) {
    case 0:
        return env->regs[R_EBX];
        break;
    case 1:
        return env->regs[R_ECX];
        break;
    case 2:
        return env->regs[R_EDX];
        break;
    case 3:
        return env->regs[R_ESI];
        break;
    case 4:
        return env->regs[R_EDI];
        break;
    case 5:
        return env->regs[R_EBP];
        break;
    }
    assert (1==0);
#endif
    return 0;
}

// Argument getting (at syscall entry)
uint64_t get_linux_x64_argnum(CPUState *cpu, syscall_ctx *ctx, uint32_t argnum) {
#if defined(TARGET_X86_64)
    CPUArchState *env = (CPUArchState*)panda_cpu_env(cpu);

    // PANDA uses x86 register names to get at the x64 registers
    switch (argnum) {
    case 0:
    	// RDI
        return env->regs[R_EDI];
        break;
    case 1:
    	// RSI
        return env->regs[R_ESI];
        break;
    case 2:
    	// RDX
        return env->regs[R_EDX];
        break;
    case 3:
    	// R10
        return env->regs[10];
        break;
    case 4:
    	// R8
        return env->regs[8];
        break;
    case 5:
    	// R9
        return env->regs[9];
        break;
    }
    assert (1==0);
#endif
    return 0;
}

uint32_t get_32_linux_x86 (CPUState *cpu, syscall_ctx *ctx, uint32_t argnum) {
    assert (argnum < 6);
    return (uint32_t) get_linux_x86_argnum(cpu, ctx, argnum);
}
uint32_t get_32_linux_x64 (CPUState *cpu, syscall_ctx *ctx, uint32_t argnum) {
    assert (argnum < 6);
    return (uint32_t) (get_linux_x64_argnum(cpu, ctx, argnum) & 0xFFFFFFFF);
}
uint32_t get_32_linux_arm (CPUState *cpu, syscall_ctx *ctx, uint32_t argnum) {
#ifdef TARGET_ARM
    CPUArchState *env = (CPUArchState*)panda_cpu_env(cpu);

#if defined(TARGET_AARCH64)
    // aarch64 regs in x0-x5
    if (ctx->profile == PROFILE_LINUX_AARCH64) {
        assert (argnum < 6);
        return (uint32_t) env->xregs[argnum];
    }
#endif
    // arm32 regs in r0-r6
    assert (argnum < 7);
    return (uint32_t) env->regs[argnum];
#else
    return 0;
#endif
}

uint32_t get_32_linux_riscv (CPUState *cpu, syscall_ctx *ctx, uint32_t argnum) {
    return (uint32_t) get_64_linux_riscv(cpu, ctx, argnum);
}

uint32_t get_32_linux_loongarch (CPUState *cpu, syscall_ctx *ctx, uint32_t argnum) {
    return (uint32_t) get_64_linux_loongarch(cpu, ctx, argnum);
}

uint32_t get_32_linux_mips (CPUState *cpu, syscall_ctx *ctx, uint32_t argnum) {
#ifdef TARGET_MIPS
    CPUArchState *env = (CPUArchState*)panda_cpu_env(cpu);

    assert (argnum < 8);
    if (ctx->no >= 4000 && ctx->no < 5000) {
        if (argnum < 4) {
            // Args 1-4 in $a0-$a3 which are regs 4-7 in gpr
            return (uint32_t) env->active_tc.gpr[argnum+4];
        } else {
            // Args 5-8 on the stack, in the guest's byte order (0 if they cannot be read)
            return (uint32_t)sc2_slow_word(cpu, argnum);
        }
#ifdef TARGET_MIPS64
    } else if (ctx->no >= 6000 && ctx->no < 7000) {
        // Args 1-8 in $a0-$a7 which are regs 4-11 in gpr
        return (uint32_t) env->active_tc.gpr[argnum+4];
    } else if (ctx->no >= 5000 && ctx->no < 6000) {
      // We're on the N64 ABI for a 64-bit guest but we want a 32 bit value
      // E.g., mips sys_inotify_add_watch has a u32 argument even on 64-bit guests. I guess
      return get_64_linux_mips(cpu, ctx, argnum) & 0xffffffff;
#endif
    } else {
        assert(0); // Unknown ABI. Should be unreachable
    }

#else
    return 0;
#endif
}

uint32_t get_32_linux_ppc (CPUState *cpu, syscall_ctx *ctx, uint32_t argnum) {
#ifdef TARGET_PPC
    CPUArchState *env = (CPUArchState*)panda_cpu_env(cpu);
    assert (argnum < 8);
    return (uint32_t) (env->gpr[3 + argnum] & 0xFFFFFFFF);
#else
    return 0;
#endif
}

uint64_t get_64_linux_x86(CPUState *cpu, syscall_ctx *ctx, uint32_t argnum) {
    assert (argnum < 6);
    return (((uint64_t) get_linux_x86_argnum(cpu, ctx, argnum)) << 32) | (get_linux_x86_argnum(cpu, ctx, argnum));
}

uint64_t get_64_linux_x64(CPUState *cpu, syscall_ctx *ctx, uint32_t argnum) {
    assert (argnum < 6);
    return (uint64_t) get_linux_x64_argnum(cpu, ctx, argnum);
}

uint64_t get_64_linux_riscv(CPUState *cpu, syscall_ctx *ctx, uint32_t argnum) {
#ifdef TARGET_RISCV
    // args in a0-a5 (x10-x15)
    CPUArchState *env = (CPUArchState*)panda_cpu_env(cpu);
    assert (argnum < 6);
    return (uint64_t)(target_ulong)env->gpr[10 + argnum];
#else
    return 0;
#endif
}

uint64_t get_64_linux_loongarch(CPUState *cpu, syscall_ctx *ctx, uint32_t argnum) {
#ifdef TARGET_LOONGARCH64
    // args in a0-a5 (r4-r9)
    CPUArchState *env = (CPUArchState*)panda_cpu_env(cpu);
    assert (argnum < 6);
    return (uint64_t) env->gpr[4 + argnum];
#else
    return 0;
#endif
}

uint64_t get_64_linux_arm(CPUState *cpu, syscall_ctx *ctx, uint32_t argnum) {
#ifdef TARGET_ARM
    CPUArchState *env = (CPUArchState*)panda_cpu_env(cpu);
#if !defined(TARGET_AARCH64)
    // arm32 regs in r0-r6
    assert (argnum < 7);
    return (((uint64_t) env->regs[argnum]) << 32) | (env->regs[argnum+1]);
#else
    // aarch64 fits 64 bit registers in regs in x0-x5
    assert (argnum < 6);
    return (uint64_t) env->xregs[argnum];
#endif
#else
    return 0;
#endif
}

uint64_t get_64_linux_mips(CPUState *cpu, syscall_ctx *ctx, uint32_t argnum) {
#ifdef TARGET_MIPS
    // A 64-bit guest may use n32 or n64 ABIs
    // Args 1-8 in $a0-$a7 which are regs 4-11 in gpr
    // With N32 ABI we should only return 32 bits worth of data
    assert (argnum < 8);
    CPUArchState *env = (CPUArchState*)panda_cpu_env(cpu);
    return (uint64_t) env->active_tc.gpr[argnum+4];
#else
    return 0;
#endif
}

uint64_t get_64_linux_ppc(CPUState *cpu, syscall_ctx *ctx, uint32_t argnum) {
#ifdef TARGET_PPC
    CPUArchState *env = (CPUArchState*)panda_cpu_env(cpu);
#if defined(TARGET_PPC64)
    assert (argnum < 8);
    return (uint64_t) env->gpr[3 + argnum];
#else
    assert (argnum < 7);
    return (((uint64_t) env->gpr[3 + argnum]) << 32) | (uint32_t)(env->gpr[3 + argnum + 1]);
#endif
#else
    return 0;
#endif
}

// Wrappers
target_long get_return_val (CPUState *cpu, syscall_ctx *ctx) {
    return profiles[ctx->profile].get_return_val(cpu);
}
target_ulong calc_retaddr (CPUState *cpu, syscall_ctx *ctx, target_ulong pc) {
#if SYSCALLS2_ENGINE
    const PandaSyscallCall *cur_call = sc2_current(cpu, nullptr);
    if (cur_call) {
        return cur_call->pc + cur_call->len;    /* the engine's: where the call returns */
    }
#endif
    return profiles[ctx->profile].calc_retaddr(cpu, pc);
}
uint32_t get_32(CPUState *cpu, syscall_ctx *ctx, uint32_t argnum) {
    return profiles[ctx->profile].get_32(cpu, ctx, argnum);
}
int32_t get_s32(CPUState *cpu, syscall_ctx *ctx, uint32_t argnum) {
    return profiles[ctx->profile].get_s32(cpu, ctx, argnum);
}
uint64_t get_64(CPUState *cpu, syscall_ctx *ctx, uint32_t argnum) {
    return profiles[ctx->profile].get_64(cpu, ctx, argnum);
}
int64_t get_s64(CPUState *cpu, syscall_ctx *ctx, uint32_t argnum) {
    return profiles[ctx->profile].get_s64(cpu, ctx, argnum);
}
uint32_t get_return_32 (CPUState *cpu, syscall_ctx *ctx, uint32_t argnum) {
    return profiles[ctx->profile].get_return_32(cpu, ctx, argnum);
}
int32_t get_return_s32(CPUState *cpu, syscall_ctx *ctx, uint32_t argnum) {
    return profiles[ctx->profile].get_return_s32(cpu, ctx, argnum);
}
uint64_t get_return_64(CPUState *cpu, syscall_ctx *ctx, uint32_t argnum) {
    return profiles[ctx->profile].get_return_64(cpu, ctx, argnum);
}
int64_t get_return_s64(CPUState *cpu, syscall_ctx *ctx, uint32_t argnum) {
    return profiles[ctx->profile].get_return_s64(cpu, ctx, argnum);
}

int32_t get_s32_generic(CPUState *cpu, syscall_ctx *ctx, uint32_t argnum) {
    return (int32_t) get_32(cpu, ctx, argnum);
}

int64_t get_s64_generic(CPUState *cpu, syscall_ctx *ctx, uint32_t argnum) {
    return (int64_t) get_64(cpu, ctx, argnum);
}

int32_t get_return_s32_generic(CPUState *cpu, syscall_ctx *ctx, uint32_t argnum) {
    return (int32_t) get_return_32(cpu, ctx, argnum);
}

int64_t get_return_s64_generic(CPUState *cpu, syscall_ctx *ctx, uint32_t argnum) {
    return (int64_t) get_return_64(cpu, ctx, argnum);
}

void sysinfo_load(int profile){
    const gchar *arch = "unknown";
#if defined(TARGET_I386)
    arch = "x86";

// x86_64 logic
#if defined(TARGET_X86_64)
    if (profile == PROFILE_LINUX_X64) {
        arch = "x64";
    }
#endif

#elif defined(TARGET_ARM)
    arch = "arm";

// aarch64 logic
#if defined(TARGET_AARCH64)
    if (profile == PROFILE_LINUX_AARCH64) {
        arch = "arm64";
    }
#endif

#elif defined(TARGET_MIPS)
    arch = "mips";

// mips64 logic
#if defined(TARGET_MIPS64)
    if (profile == PROFILE_LINUX_MIPS64) {
        arch = "mips64";
    }else if (profile == PROFILE_LINUX_MIPS64N32){
        arch = "mips64n32";
    }
#endif
#elif defined(TARGET_RISCV64)
    arch = "riscv64";

#elif defined(TARGET_RISCV32)
    arch = "riscv32";

#elif defined(TARGET_LOONGARCH64)
    arch = "loongarch64";

#elif defined(TARGET_PPC)
    arch = "ppc";

// ppc64 logic
#if defined(TARGET_PPC64)
    if (profile == PROFILE_LINUX_PPC64) {
        arch = "ppc64";
    }
#endif
#else
    // will fail on dlopen because dso file won't exist
    arch = "unknown";
#endif
    load_syscall_info(arch, (syscall_info_t**)&profiles[profile].syscall_info, (syscall_meta_t**)&profiles[profile].syscall_meta);
}

void sysinfo_load_profile(int profile, syscall_info_t **syscall_info, syscall_meta_t **syscall_meta){
    if (profile < 0 || profile >= PROFILE_LAST || !profiles[profile].table) {
        std::cerr << PANDA_MSG "ERROR no profile " << profile << std::endl;
        *syscall_info = NULL;
        *syscall_meta = NULL;
        return;
    }
    if (profiles[profile].syscall_info == NULL){
        sysinfo_load(profile);
    }
    *syscall_info = (syscall_info_t*)profiles[profile].syscall_info;
    *syscall_meta = (syscall_meta_t*)profiles[profile].syscall_meta;
    if (*syscall_info == NULL){
        printf("syscall_info is NULL\n");
    }
}

#if SYSCALLS2_ENGINE
static bool engine_mode;
#define SC2_NB 1024                         /* numbers 0-1023 apart; the rest share one */
#if defined(TARGET_X86_64)
#define SC2_NABI 4                          /* x86_64, i386: int 0x80, sysenter, compat syscall */
#elif defined(TARGET_I386)
#define SC2_NABI 2                          /* int 0x80, sysenter */
#elif defined(TARGET_AARCH64)
#define SC2_NABI 2                          /* AArch64, AArch32 */
#elif defined(TARGET_PPC64)
#define SC2_NABI 3                          /* sc, sc from a 32-bit task, scv */
#else
#define SC2_NABI 1
#endif
#if defined(TARGET_MIPS)
#undef SC2_NB
#define SC2_NB 7000                         /* o32 4000-, n64 5000-, n32 6000- */
#endif
static int engine_abi[SC2_NABI];                        /* the engine's handles, by our ABI id */
static ProfileType engine_profile[SC2_NABI];
static uint8_t engine_want[SC2_NABI][SC2_NB + 1];      /* what the engine was told */

/* A raw argument word the engine does not capture: MIPS o32's 5th to 8th, on the user stack in
 * the guest's byte order (0 if it cannot be read) */
static uint64_t sc2_slow_word(CPUState *cpu, unsigned i)
{
#if defined(TARGET_MIPS)
    CPUArchState *env = (CPUArchState *)panda_cpu_env(cpu);
    uint8_t b[4];

    if (i >= 4 && panda_virtual_memory_read(cpu, env->active_tc.gpr[29] + 16 + (i - 4) * 4,
                                            b, 4) >= 0) {
        return TARGET_BIG_ENDIAN ? (uint32_t)b[0] << 24 | b[1] << 16 | b[2] << 8 | b[3]
                                 : (uint32_t)b[3] << 24 | b[2] << 16 | b[1] << 8 | b[0];
    }
#endif
    return 0;
}

#endif

#include "sc2_dispatch.inc"

/* ### Engine pairing (SYSCALLS2_ENGINE) ################################## */
/*
 * Linux guests: the engine recognizes the calls of the ABIs declared here, keeps each one whose
 * return a callback wants (with its syscall_ctx_t, PandaSyscallCall data), and pairs it with its
 * return by task (panda/syscall-pair.h). syscalls2 runs its
 * generated switches from the engine's deliveries: the entry before the trap, the return once
 * the task is back in user mode at the return address. A return the kernel restarts (the
 * task traps again: a new entry) and an execve that succeeded have no return callback, as
 * before; a vfork or clone child's first return (CHILD) is delivered as a return of its
 * caller's call (the caller's own return follows).
 */
#if SYSCALLS2_ENGINE
static void engine_set(uint8_t *set, unsigned n)
{
    set[n >> 3] |= 1u << (n & 7);
}

/* A Linux ABI's facts: the calls that never return to their caller, execve, the calls that
 * start a child at their return address */
struct LinuxAbi {
    uint32_t form;
    ProfileType profile;
    uint8_t nr_reg, ret_reg, args[6], ret_skip;
    std::vector<unsigned> noreturn, ctx_replace, shared_child;
    uint8_t err_flag;                       /* PandaSyscallAbi.err_flag */
    uint8_t arg_off[6];
};

#if defined(TARGET_X86_64)

/*
 * A 32-bit task enters through its vDSO's __kernel_vsyscall: push ecx, edx, ebp; then
 * "mov %esp, %ebp; sysenter" (Intel) or "mov %ecx, %ebp; syscall" (AMD), then "int $0x80".
 * The kernel reads argument 6 where ebp was pushed (at ebp for sysenter, which loses esp; at
 * esp for syscall), takes argument 2 from ebp after a syscall (which loses ecx), returns past the
 * int $0x80 and restarts a call there. syscalls2 reports these under its i386 profile.
 */
#define SC2_I386_EXITS { 1, 252, 119, 173 }, { 11, 358 }, { 2, 120, 190, 435 }
static const LinuxAbi linux_abis[SC2_NABI] = {
    { PANDA_SYSCALL_FORM_X86_SYSCALL, PROFILE_LINUX_X64, 0, 0, { 7, 6, 2, 10, 8, 9 }, 0,
      { 60, 231, 15 }, { 59, 322 }, { 56, 57, 58, 435 } },
    { PANDA_SYSCALL_FORM_X86_INT80, PROFILE_LINUX_X86_INT80, 0, 0, { 3, 1, 2, 6, 7, 5 }, 0,
      SC2_I386_EXITS },
    { PANDA_SYSCALL_FORM_X86_SYSENTER, PROFILE_LINUX_X86, 0, 0,
      { 3, 1, 2, 6, 7, PANDA_SYSCALL_ARG_MEM(5) }, 2, SC2_I386_EXITS },
    { PANDA_SYSCALL_FORM_X86_SYSCALL32, PROFILE_LINUX_X86, 0, 0,
      { 3, 5, 2, 6, 7, PANDA_SYSCALL_ARG_MEM(4) }, 2, SC2_I386_EXITS },
};
#elif defined(TARGET_I386)
/* A 32-bit kernel: int 0x80, and the vDSO's sysenter (as on x86_64 above) */
#define SC2_I386_EXITS { 1, 252, 119, 173 }, { 11, 358 }, { 2, 120, 190, 435 }
static const LinuxAbi linux_abis[SC2_NABI] = {
    { PANDA_SYSCALL_FORM_X86_INT80, PROFILE_LINUX_X86_INT80, 0, 0, { 3, 1, 2, 6, 7, 5 }, 0,
      SC2_I386_EXITS },
    { PANDA_SYSCALL_FORM_X86_SYSENTER, PROFILE_LINUX_X86, 0, 0,
      { 3, 1, 2, 6, 7, PANDA_SYSCALL_ARG_MEM(5) }, 2, SC2_I386_EXITS },
};
#elif defined(TARGET_AARCH64)
static const LinuxAbi linux_abis[SC2_NABI] = {
    { PANDA_SYSCALL_FORM_A64_SVC, PROFILE_LINUX_AARCH64, 8, 0, { 0, 1, 2, 3, 4, 5 }, 0,
      { 93, 94, 139 }, { 221, 281 }, { 220, 435 } },
    { PANDA_SYSCALL_FORM_A32_SVC, PROFILE_LINUX_ARM, 7, 0, { 0, 1, 2, 3, 4, 5 }, 0,
      { 1, 248, 119, 173 }, { 11, 387 }, { 2, 120, 190, 435 } },
};
#elif defined(TARGET_ARM)
/* An AArch32 kernel (EABI) */
static const LinuxAbi linux_abis[SC2_NABI] = {
    { PANDA_SYSCALL_FORM_A32_SVC, PROFILE_LINUX_ARM, 7, 0, { 0, 1, 2, 3, 4, 5 }, 0,
      { 1, 248, 119, 173 }, { 11, 387 }, { 2, 120, 190, 435 } },
};
#elif defined(TARGET_RISCV64)
static const LinuxAbi linux_abis[SC2_NABI] = {
    { PANDA_SYSCALL_FORM_RISCV_ECALL, PROFILE_LINUX_RISCV64, 17, 10, { 10, 11, 12, 13, 14, 15 },
      0, { 93, 94, 139 }, { 221, 281 }, { 220, 435 } },
};
#elif defined(TARGET_RISCV32)
/* The generic numbers of a 32-bit kernel (no time32 calls); a 64-bit argument is two consecutive
 * registers, the low half first */
static const LinuxAbi linux_abis[SC2_NABI] = {
    { PANDA_SYSCALL_FORM_RISCV_ECALL, PROFILE_LINUX_RISCV32, 17, 10, { 10, 11, 12, 13, 14, 15 },
      0, { 93, 94, 139 }, { 221, 281 }, { 220, 435 } },
};
#elif defined(TARGET_LOONGARCH64)
/* The generic numbers, as riscv64: the number in $a7 (r11), arguments in $a0-$a5, the return in
 * $a0 */
static const LinuxAbi linux_abis[SC2_NABI] = {
    { PANDA_SYSCALL_FORM_LOONGARCH_SYSCALL, PROFILE_LINUX_LOONGARCH64, 11, 4, { 4, 5, 6, 7, 8, 9 },
      0, { 93, 94, 139 }, { 221, 281 }, { 220, 435 } },
};
#elif defined(TARGET_MIPS)
/*
 * One trap for every ABI: numbers 4000- are o32, 5000- n64, 6000- n32 (mips64 targets; the
 * switch picks the profile by number). An error sets $a3 and leaves the positive error number in
 * $v0. n32 and n64 pass arguments 5 and 6 in $a4 and $a5 ($8, $9); o32 on the stack, 16 and 20
 * bytes above $sp, which syscalls2's own argument getters read: the o32 declaration has four
 * arguments (the engine reading two words of user memory at every entry cost a fifth of a
 * storm's throughput), and an o32 task's on mips64 are syscalls2's to read too.
 */
#define SC2_MIPS_O32_EXITS { 4001, 4246, 4119, 4193 }, { 4011, 4356 }, { 4120, 4435 }
#if defined(TARGET_MIPS64)
static const LinuxAbi linux_abis[SC2_NABI] = {
    { PANDA_SYSCALL_FORM_MIPS_SYSCALL, PROFILE_LINUX_MIPS64, 2, 2, { 4, 5, 6, 7, 8, 9 }, 0,
      { 4001, 4246, 4119, 4193, 5058, 5205, 5211, 6058, 6205, 6211 },
      { 4011, 4356, 5057, 5316, 6057, 6320 }, { 4120, 4435, 5055, 5435, 6055, 6435 },
      PANDA_SYSCALL_ERR_REG(7) },
};
#else
static const LinuxAbi linux_abis[SC2_NABI] = {
    { PANDA_SYSCALL_FORM_MIPS_SYSCALL, PROFILE_LINUX_MIPS32, 2, 2, { 4, 5, 6, 7, 0xff, 0xff }, 0,
      SC2_MIPS_O32_EXITS, PANDA_SYSCALL_ERR_REG(7) },
};
#endif
#elif defined(TARGET_PPC)
/* sc sets CR0.SO on an error, with the positive error number in r3; scv returns -errno */
#define SC2_PPC_EXITS { 1, 234, 119, 172 }, { 11, 362 }, { 120, 189, 435 }
static const LinuxAbi linux_abis[SC2_NABI] = {
#if defined(TARGET_PPC64)
    { PANDA_SYSCALL_FORM_PPC_SC, PROFILE_LINUX_PPC64, 0, 3, { 3, 4, 5, 6, 7, 8 }, 0,
      SC2_PPC_EXITS, PANDA_SYSCALL_ERR_PPC_SO },
    { PANDA_SYSCALL_FORM_PPC_SC32, PROFILE_LINUX_PPC, 0, 3, { 3, 4, 5, 6, 7, 8 }, 0,
      SC2_PPC_EXITS, PANDA_SYSCALL_ERR_PPC_SO },
    { PANDA_SYSCALL_FORM_PPC_SCV, PROFILE_LINUX_PPC64, 0, 3, { 3, 4, 5, 6, 7, 8 }, 0,
      SC2_PPC_EXITS, 0 },
#else
    { PANDA_SYSCALL_FORM_PPC_SC, PROFILE_LINUX_PPC, 0, 3, { 3, 4, 5, 6, 7, 8 }, 0,
      SC2_PPC_EXITS, PANDA_SYSCALL_ERR_PPC_SO },
#endif
};
#endif

/*
 * Whether syscall_ctx_t.asid of ABI @abi's number @no is taken at its entry for its return: a
 * shared_child call (its child's first return runs in another task), and, where the asid is a
 * hardware ASID that the kernel recycles or keeps per CPU (MIPS, PowerPC, LoongArch), every call.
 */
static bool sc2_asid_kept(unsigned abi, int64_t no)
{
#if defined(TARGET_MIPS) || defined(TARGET_PPC) || defined(TARGET_LOONGARCH64)
    return true;
#else
    for (unsigned n : linux_abis[abi].shared_child) {
        if ((int64_t)n == no) {
            return true;
        }
    }
    return false;
#endif
}

/* Declare the Linux ABIs. The engine takes the task key from the task locator (linux_task,
 * loaded before); task_key=false pairs on the call key. False if the engine refuses (syscalls2
 * does not load). */
static bool engine_init(void *self, bool task_key)
{
    if (!panda_syscall_consumer(self, engine_call, nullptr, sizeof(sc2_data))) {
        return false;
    }
    if (!task_key) {
        PandaTaskKeyDecl call = { sizeof(PandaTaskKeyDecl), PANDA_TASK_KEY_CALL, 0, nullptr,
                                  nullptr };
        if (!panda_task_key_declare(self, &call)) {
            return false;
        }
    }
    for (unsigned a = 0; a < SC2_NABI; a++) {
        const LinuxAbi &L = linux_abis[a];
        static uint8_t sets[SC2_NABI][3][SC2_NB / 8 + 1];
        PandaSyscallAbi abi = {};

        for (unsigned n : L.noreturn) engine_set(sets[a][0], n);
        for (unsigned n : L.ctx_replace) engine_set(sets[a][1], n);
        for (unsigned n : L.shared_child) engine_set(sets[a][2], n);
        abi.size = sizeof(abi);
        abi.id = a;
        abi.form = L.form;
        abi.nbits = SC2_NB;
        abi.nr_reg = L.nr_reg;
        abi.nr_width = 32;          /* Linux takes the number as an int */
        abi.ret_reg = L.ret_reg;
        abi.nargs = 6;
        while (abi.nargs && L.args[abi.nargs - 1] == 0xff) {
            abi.nargs--;                    /* the rest are not declared */
        }
        memcpy(abi.arg_reg, L.args, 6);
        abi.ret_skip = L.ret_skip;
        abi.err_flag = L.err_flag;
        memcpy(abi.arg_off, L.arg_off, 6);
        abi.err_min = -4095;
        abi.noreturn = sets[a][0];
        abi.ctx_replace = sets[a][1];
        abi.shared_child = sets[a][2];
        engine_profile[a] = L.profile;
        engine_abi[a] = panda_syscall_abi_declare(self, &abi);
        if (engine_abi[a] < 0) {
            return false;
        }
    }
    sc2_engine_start();
    return true;
}
#else
bool syscalls2_current_call(CPUState *cpu, uint64_t *id, uint32_t *flags)
{
    return false;
}

int syscalls2_raw_add(on_all_sys_enter_raw_with_context_t fn, void *opaque,
                      syscalls2_raw_pick_t pick)
{
    return -1;
}

bool syscalls2_raw_remove(int handle)
{
    return false;
}

int syscalls2_call_profile(const struct PandaSyscallCall *call)
{
    return -1;
}

bool syscalls2_current_args(CPUState *cpu, int64_t *nr, uint64_t args[6])
{
    return false;
}

static void sc2_changed(unsigned l)
{
}
#endif /* SYSCALLS2_ENGINE */


/* ### API calls ######################################################## */
/*!
 * @brief Returns a pointer to the meta-information for the specified syscall.
 */
target_long get_syscall_retval(CPUState *cpu) {
    return profiles[default_profile].get_return_val(cpu);
}

/*!
 * @brief Returns a pointer to the meta-information for the specified syscall.
 */
const syscall_info_t *get_syscall_info(uint32_t callno) {
    if (!load_info){
        return NULL;
    }
    if (profiles[default_profile].syscall_info == NULL){
        sysinfo_load(default_profile);
    }
    syscall_info_t *info = (syscall_info_t*)profiles[default_profile].syscall_info;
    return (const syscall_info_t *)&info[callno];
}

/*!
 * @brief Returns a pointer to the array containing the meta-information
 * for all syscalls.
 */
const syscall_meta_t *get_syscall_meta(void) { 
    if (!load_info){
        return NULL;
    }
    if (profiles[default_profile].syscall_meta == NULL){
        sysinfo_load(default_profile);
    }
    return (const syscall_meta_t*)profiles[default_profile].syscall_meta;
}


/* ### Plugin bootstrapping ############################################# */
/* Host-only transient state: subscriptions, profile and backend selection survive.
 */
static void syscalls2_reset_transient(void *)
{
    /* the engine's pending calls go with the engine's reset */
}

bool init_plugin(void *self) {
// Don't bother if we're not on a supported target
#if defined(TARGET_I386) || defined(TARGET_ARM) || defined(TARGET_MIPS) || defined(TARGET_RISCV) || \
    defined(TARGET_PPC) || defined(TARGET_LOONGARCH64)
    panda_arg_list *plugin_args = panda_get_args(PLUGIN_NAME);

    // Unused in some architectures
    [[maybe_unused]]const char *abi = panda_parse_string_opt(plugin_args, "abi", NULL, "Syscall ABI if a nonstandard value is used. Currently supported for mips(64) with values: n64, n32, and o32");

    default_profile = PROFILE_LAST;
    if (panda_os_familyno == OS_UNKNOWN)
    {
        std::cerr << PANDA_MSG "ERROR No OS profile specified. You can choose one with the -os switch, eg: '-os linux-32-debian-3.2.81-486' " << std::endl;
        return false;
    }
    else if (panda_os_familyno == OS_LINUX) {

#if defined(TARGET_I386)
#if !defined(TARGET_X86_64)
        std::cerr << PANDA_MSG "using profile for linux x86 32-bit" << std::endl;
        default_profile = PROFILE_LINUX_X86;
#else
        std::cerr << PANDA_MSG "using profile for linux x64 64-bit" << std::endl;
        default_profile = PROFILE_LINUX_X64;
#endif
#endif
#if defined(TARGET_ARM)
#if !defined(TARGET_AARCH64)
        std::cerr << PANDA_MSG "using profile for linux arm" << std::endl;
        default_profile = PROFILE_LINUX_ARM;
#else
        std::cerr << PANDA_MSG "using profile for linux aarch64" << std::endl;
        default_profile = PROFILE_LINUX_AARCH64;
#endif
#endif
    
#if defined(TARGET_MIPS)
#if defined(TARGET_MIPS64)
        std::cerr << PANDA_MSG "using profile for linux mips64" << std::endl;
        default_profile = PROFILE_LINUX_MIPS64;
#else
        std::cerr << PANDA_MSG "using profile for linux mips32" << std::endl;
        default_profile = PROFILE_LINUX_MIPS32;
#endif
#endif
#if defined(TARGET_RISCV64)
        std::cerr << PANDA_MSG "using profile for linux riscv64" << std::endl;
        default_profile = PROFILE_LINUX_RISCV64;
#endif
#if defined(TARGET_RISCV32)
        std::cerr << PANDA_MSG "using profile for linux riscv32" << std::endl;
        default_profile = PROFILE_LINUX_RISCV32;
#endif
#if defined(TARGET_LOONGARCH64)
        std::cerr << PANDA_MSG "using profile for linux loongarch64" << std::endl;
        default_profile = PROFILE_LINUX_LOONGARCH64;
#endif

#if defined(TARGET_PPC)
#if !defined(TARGET_PPC64)
        std::cerr << PANDA_MSG "using profile for linux ppc" << std::endl;
        default_profile = PROFILE_LINUX_PPC;
#else
        std::cerr << PANDA_MSG "using profile for linux ppc64" << std::endl;
        default_profile = PROFILE_LINUX_PPC64;
#endif
#endif
    } else {
        std::cerr << PANDA_MSG "ERROR syscalls2 supports Linux guests only: it has no system-call profile for '"
                  << panda_os_name << "'" << std::endl;
        panda_free_args(plugin_args);
        return false;
    }

    // make sure a system calls profile has been loaded
    if(default_profile == PROFILE_LAST){
        std::cerr << PANDA_MSG "ERROR Couldn't find a syscall profile for the specified OS" << std::endl;
        return false;
    }

    // parse arguments and initialize callbacks & info api
    // The engine recognizes and pairs the calls (task_key=false: pair with the call key, for
    // tests)
    const char *tk = panda_parse_string_opt(plugin_args, "task_key", "true",
        "Linux: pair returns by task key (true) or by call key (false)");
    bool task_key = strcmp(tk, "false") != 0 && strcmp(tk, "0") != 0;
    // the task locator (the task key; on MIPS also syscall_ctx_t.asid), before the ABIs
    panda_require("linux_task");
    if (!engine_init(self, task_key)) {
        std::cerr << PANDA_MSG "ERROR the engine refused the system-call declarations" << std::endl;
        panda_syscall_consumer_release(self);
        panda_free_args(plugin_args);
        return false;
    }

    // load system call info
    if (panda_parse_bool_opt(plugin_args, "load-info", "Load systemcall information for the selected os.")) {
        load_info = true;
#if defined(TARGET_PPC) && defined(TARGET_PPC64)
        // Ensure the 32-bit profile info is loaded, as we may drop into 32-bit compat mode
        sysinfo_load(PROFILE_LINUX_PPC);
#endif
    }

    // done parsing arguments
    panda_free_args(plugin_args);
    if (!panda_register_transient_reset(self, syscalls2_reset_transient, nullptr)) {
        std::cerr << PANDA_MSG "syscalls2 requires a transient reset registration" << std::endl;
        panda_syscall_consumer_release(self);
        panda_unregister_callbacks(self);
        return false;
    }
#else //not x86/arm/mips/ppc
    #error
    fprintf(stderr,"The syscalls plugin is not currently supported on this platform.\n");
    return false;
#endif // x86/arm/mips

    // Blocks translated before are not a concern: the engine dropped them when the ABIs were
    // declared.
    return true;
}

void uninit_plugin(void *self) {
    syscalls2_reset_transient(nullptr);
    // the engine drops the blocks that call into this plugin (it flushes)
    panda_syscall_consumer_release(self);
    engine_mode = false;
}

/* vim:set tabstop=4 softtabstop=4 expandtab: */
