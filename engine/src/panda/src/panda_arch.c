#include "panda/common.h"
#include "panda/plugin.h"
#include "panda/guest-write.h"

/* (not kernel-doc)
 * panda_in_kernel_mode() - Determine if guest is in kernel.
 * @cpu: Cpu state.
 *
 * Determines if guest is currently executing in kernel mode, e.g. execution privilege level.
 *
 * Return: True if in kernel, false otherwise.
 */
bool panda_in_kernel_mode(const CPUState *cpu) {
    CPUArchState *env = cpu_env((CPUState*) cpu);
#if defined(TARGET_I386)
    return ((env->hflags & HF_CPL_MASK) == 0);
#elif defined(TARGET_ARM)
    // See target/arm/cpu.h arm_current_el
    if (env->aarch64) {
        return extract32(env->pstate, 2, 2) > 0;
    }
    // Note: returns true for non-SVC modes (hypervisor, monitor, system, etc).
    // See: https://www.keil.com/pack/doc/cmsis/Core_A/html/group__CMSIS__CPSR__M.html
    return ((env->uncached_cpsr & CPSR_M) > ARM_CPU_MODE_USR);
#elif defined(TARGET_PPC)
    /* MSR[PR] set is problem (user) state: kernel mode is PR clear. */
    return !((env->msr >> MSR_PR) & 1);
#elif defined(TARGET_MIPS)
    return (env->hflags & MIPS_HFLAG_KSU) == MIPS_HFLAG_KM;
#elif defined(TARGET_LOONGARCH)
    return (env_sys(env)->CSR_CRMD & 3) == 0;
#elif defined(TARGET_RISCV)
    // RISC-V privilege modes: 0=U-mode, 1=S-mode, 3=M-mode
    // Both supervisor (S) and machine (M) modes are considered kernel mode
    // Check the privilege bits in mstatus CSR
    return (env->priv >= PRV_S);
#else
#error "panda_in_kernel_mode() not implemented for target architecture."
    return false;
#endif
}


/* (not kernel-doc)
 * panda_in_kernel() - Determine if guest is in kernel.
 * @cpu: Cpu state.
 *
 * Determines if guest is currently executing in kernel mode, e.g. execution privilege level.
 * DEPRECATED.
 * 
 * Return: True if in kernel, false otherwise.
 */
bool panda_in_kernel(const CPUState *cpu) {
    return panda_in_kernel_mode(cpu);
}


/* (not kernel-doc)
 * address_in_kernel_code_linux() - Determine if virtual address is in kernel.                                                                           *                                                                                                                       
 * @addr: Virtual address to check.
 *
 * Checks the top bit of the address to determine if the address is in
 * kernel space. Checking the MSB means this should work even if KASLR
 * is enabled.
 *
 * Return: True if address is in kernel, false otherwise.
 */
bool address_in_kernel_code_linux(target_ulong addr){
    // TODO: Find a way to ask QEMU what the permissions are on an area.
    #if (defined(TARGET_ARM) && !defined(TARGET_AARCH64)) || (defined(TARGET_I386) && !defined(TARGET_X86_64))
    // I386: https://elixir.bootlin.com/linux/latest/source/arch/x86/include/asm/page_32_types.h#L18
    // ARM32: https://people.kernel.org/linusw/how-the-arm32-kernel-starts
    // ARM has a variable VMSPLIT. Technically this can be several values,
    // but the most common offset is 0xc0000000. 
    target_ulong vmsplit =  0xc0000000;
    return addr >= vmsplit;
    #else
    // MIPS32: https://elixir.bootlin.com/linux/latest/source/arch/mips/include/asm/mach-malta/spaces.h#L36
    // https://techpubs.jurassic.nl/manuals/0620/developer/DevDriver_PG/sgi_html/ch01.html
    // https://www.kernel.org/doc/html/latest/vm/highmem.html
    // x86_64: https://github.com/torvalds/linux/blob/master/Documentation/x86/x86_64/mm.rst
    // If addr MSB set -> kernelspace!
    // AARCH64: https://elixir.bootlin.com/linux/latest/source/arch/arm64/include/asm/memory.h#L45
    target_ulong msb_mask = ((target_ulong)1 << ((sizeof(target_long) * 8) - 1));
    return msb_mask & addr;
    #endif
}


/* (not kernel-doc)
 * panda_in_kernel_code_linux() - Determine if current pc is kernel code.
 * @cpu: Cpu state.
 *
 * Determines if guest is currently executing kernelspace code,
 * regardless of privilege level.  Necessary because there's a small
 * bit of kernelspace code that runs AFTER a switch to usermode
 * privileges.  Therefore, certain analysis logic can't rely on
 * panda_in_kernel_mode() alone. 
 *
 * Return: true if pc is in kernel, false otherwise.
 */
bool panda_in_kernel_code_linux(CPUState *cpu) {
    return address_in_kernel_code_linux(panda_current_pc(cpu));
}


/* (not kernel-doc)
 * panda_current_ksp() - Get guest kernel stack pointer.
 * @cpu: Cpu state.
 * 
 * Return: Guest pointer value.
 */
target_ulong panda_current_ksp(CPUState *cpu) {
    CPUArchState *env = cpu_env(cpu);
#if defined(TARGET_I386)
    if (panda_in_kernel(cpu)) {
        // Return directly the ESP register value.
        return env->regs[R_ESP];
    } else {
        // Returned kernel ESP stored in the TSS.
        // Related reading: https://css.csail.mit.edu/6.858/2018/readings/i386/c07.htm
        const uint32_t esp0 = 4;
        const target_ulong tss_base = ((CPUX86State *)env)->tr.base + esp0;
        target_ulong kernel_esp = 0;
        if (panda_virtual_memory_rw(cpu, tss_base, (uint8_t *)&kernel_esp, sizeof(kernel_esp), false ) < 0) {
            return 0;
        }
        return kernel_esp;
    }
#elif defined(TARGET_ARM)
    if(env->aarch64) {
        return env->sp_el[1];
    } else {
        if ((env->uncached_cpsr & CPSR_M) == ARM_CPU_MODE_SVC) {
            return env->regs[13];
        }else {
            // Read banked R13 for SVC mode to get the kernel SP (1=>SVC bank from target/arm/internals.h)
            return env->banked_r13[1];
        }
    }
#elif defined(TARGET_PPC)
    // R1 on PPC.
    return env->gpr[1];
#elif defined(TARGET_MIPS)
    return env->active_tc.gpr[MIPS_SP];
#elif defined(TARGET_LOONGARCH)
    return env->gpr[3];
#elif defined(TARGET_RISCV)
    // For RISC-V, stack pointer is x2/sp
    // In kernel mode, we return the current sp register
    // For how stack works in RISC-V, see:
    // https://github.com/riscv/riscv-elf-psabi-doc/blob/master/riscv-elf.md
    return env->gpr[2];
#else
#error "panda_current_ksp() not implemented for target architecture."
    return 0;
#endif
}


/*
 * The Linux kernel's calling convention for its own C functions, per architecture: where the
 * n-th argument (a word-sized slot) is at a function's first instruction. One table for the
 * engine, its plugins and pandare2 (panda_kernel_func_arg_loc in plugin.h). It is not the
 * system-call ABI (panda_get_syscall_arg): x86_64's fourth argument is rcx here, a different register there.
 */
#if defined(TARGET_I386)
typedef struct { const char *name; int8_t reg; } kfa_reg;
#if defined(TARGET_X86_64)
static const kfa_reg kfa_x86_64[] = { {"rdi", R_EDI}, {"rsi", R_ESI}, {"rdx", R_EDX},
                                      {"rcx", R_ECX}, {"r8", 8}, {"r9", 9} };
#endif
/* i386 kernels are built with -mregparm=3 (asmlinkage functions take all on the stack) */
static const kfa_reg kfa_i386[] = { {"eax", R_EAX}, {"edx", R_EDX}, {"ecx", R_ECX} };
#elif defined(TARGET_ARM)
static const char *const kfa_arm[] = { "r0", "r1", "r2", "r3" };
#if defined(TARGET_AARCH64)
static const char *const kfa_aarch64[] = { "x0", "x1", "x2", "x3", "x4", "x5", "x6", "x7" };
#endif
#elif defined(TARGET_MIPS)
static const char *const kfa_mips[] = { "a0", "a1", "a2", "a3", "a4", "a5", "a6", "a7" };
#elif defined(TARGET_PPC)
#define KFA_GPR(i) "r" #i
static const char *const kfa_ppc[] = { KFA_GPR(3), KFA_GPR(4), KFA_GPR(5), KFA_GPR(6),
                                       KFA_GPR(7), KFA_GPR(8), KFA_GPR(9), KFA_GPR(10) };
#elif defined(TARGET_RISCV) || defined(TARGET_LOONGARCH)
static const char *const kfa_a[] = { "a0", "a1", "a2", "a3", "a4", "a5", "a6", "a7" };
#endif

#define KFA_IN_REG(nm, r, sz) do { loc->kind = PANDA_ARG_IN_REG; loc->name = (nm); \
        loc->reg = (r); loc->size = (sz); loc->sp_offset = 0; return true; } while (0)
#define KFA_ON_STACK(off, sz) do { loc->kind = PANDA_ARG_ON_STACK; loc->name = "stack"; \
        loc->reg = -1; loc->size = (sz); loc->sp_offset = (off); return true; } while (0)

bool panda_kernel_func_arg_loc(CPUState *cpu, int n, panda_arg_loc *loc) {
    if (!cpu || !loc || n < 0 || n >= PANDA_KERNEL_FUNC_ARGS_MAX) {
        return false;
    }
    CPUArchState *env = cpu_env(cpu);
    (void)env;
#if defined(TARGET_I386)
#if defined(TARGET_X86_64)
    if (env->hflags & HF_LMA_MASK) {        /* x86_64: the SysV ABI, then the stack */
        if (n < 6) KFA_IN_REG(kfa_x86_64[n].name, kfa_x86_64[n].reg, 8);
        KFA_ON_STACK(8 + 8 * (n - 6), 8);   /* above the return address */
    }
#endif
    if (n < 3) KFA_IN_REG(kfa_i386[n].name, kfa_i386[n].reg, 4);
    KFA_ON_STACK(4 + 4 * (n - 3), 4);
#elif defined(TARGET_ARM)
#if defined(TARGET_AARCH64)
    if (is_a64(env)) {                      /* AAPCS64 */
        if (n < 8) KFA_IN_REG(kfa_aarch64[n], n, 8);
        KFA_ON_STACK(8 * (n - 8), 8);
    }
#endif
    if (n < 4) KFA_IN_REG(kfa_arm[n], n, 4);    /* AAPCS (EABI) */
    KFA_ON_STACK(4 * (n - 4), 4);
#elif defined(TARGET_MIPS)
#if defined(TARGET_MIPS64)
    if (n < 8) KFA_IN_REG(kfa_mips[n], 4 + n, 8);  /* n64: $4-$11 */
    KFA_ON_STACK(8 * (n - 8), 8);
#else
    if (n < 4) KFA_IN_REG(kfa_mips[n], 4 + n, 4);  /* o32: $4-$7, home slots for them on the stack */
    KFA_ON_STACK(4 * n, 4);
#endif
#elif defined(TARGET_PPC)
#if defined(TARGET_PPC64)
    if ((env->msr >> MSR_SF) & 1) {
        /* 64-bit: eight GPRs from r3. The stack's parameter area differs between ELFv1 and ELFv2. */
        if (n < 8) KFA_IN_REG(kfa_ppc[n], 3 + n, 8);
        return false;
    }
#endif
    if (n < 8) KFA_IN_REG(kfa_ppc[n], 3 + n, 4);   /* SysV ppc32 */
    KFA_ON_STACK(8 + 4 * (n - 8), 4);       /* above the back chain and the LR save word */
#elif defined(TARGET_RISCV)
    if (n < 8) KFA_IN_REG(kfa_a[n], 10 + n, (int)sizeof(target_ulong));   /* x10-x17 */
    KFA_ON_STACK((int)sizeof(target_ulong) * (n - 8), (int)sizeof(target_ulong));
#elif defined(TARGET_LOONGARCH)
    if (n < 8) KFA_IN_REG(kfa_a[n], 4 + n, 8);     /* r4-r11 */
    KFA_ON_STACK(8 * (n - 8), 8);
#else
#error "panda_kernel_func_arg_loc() not implemented for target architecture."
#endif
    return false;
}

#undef KFA_IN_REG
#undef KFA_ON_STACK

bool panda_kernel_func_arg(CPUState *cpu, int n, uint64_t *value) {
    panda_arg_loc loc;
    if (!value || !panda_kernel_func_arg_loc(cpu, n, &loc)) {
        return false;
    }
    CPUArchState *env = cpu_env(cpu);
    uint64_t v = 0;
    if (loc.kind == PANDA_ARG_IN_REG) {
#if defined(TARGET_I386)
        v = env->regs[loc.reg];
#elif defined(TARGET_ARM)
#if defined(TARGET_AARCH64)
        if (is_a64(env)) {
            v = env->xregs[loc.reg];
        } else
#endif
        v = env->regs[loc.reg];
#elif defined(TARGET_MIPS)
        v = env->active_tc.gpr[loc.reg];
#elif defined(TARGET_PPC) || defined(TARGET_RISCV) || defined(TARGET_LOONGARCH)
        v = (target_ulong)env->gpr[loc.reg];   /* riscv32: the field is 64 bits, its high half stale */
#endif
    } else {
        uint8_t b[8];
        target_ulong sp = panda_current_sp(cpu);
        if (panda_virtual_memory_read(cpu, sp + loc.sp_offset, b, loc.size) < 0) {
            return false;
        }
        for (int i = 0; i < loc.size; i++) {
#if TARGET_BIG_ENDIAN
            v = (v << 8) | b[i];
#else
            v |= (uint64_t)b[i] << (8 * i);
#endif
        }
    }
    if (loc.size == 4) {
        v = (uint32_t)v;
    }
    *value = v;
    return true;
}


/* (not kernel-doc)
 * panda_current_sp() - Get current guest stack pointer.
 * @cpu: Cpu state.
 * 
 * Return: Returns guest pointer.
 */
target_ulong panda_current_sp(const CPUState *cpu) {
    CPUArchState *env = cpu_env((CPUState *)cpu);
#if defined(TARGET_I386)
    // valid on x86 and x86_64
    return env->regs[R_ESP];
#elif defined(TARGET_ARM)
    if (env->aarch64) {
        // X31 on AARCH64.
        return env->xregs[31];
    } else {
        // R13 on ARM.
        return env->regs[13];
    }
#elif defined(TARGET_PPC)
    // R1 on PPC.
    return env->gpr[1];
#elif defined(TARGET_MIPS)
    return env->active_tc.gpr[MIPS_SP];
#elif defined(TARGET_LOONGARCH)
    return env->gpr[3];
#elif defined(TARGET_RISCV)
    // For RISC-V, stack pointer is x2/sp
    return env->gpr[2];
#else
#error "panda_current_sp() not implemented for target architecture."
    return 0;
#endif
}


/* (not kernel-doc)
 * panda_get_retval() - Get return value for function.
 * @cpu: Cpu state.
 *
 * This function provides a platform-independent abstraction for
 * retrieving a call return value. It still has to be used in the
 * proper context to retrieve a meaningful value, such as just after a
 * RET instruction under x86.
 *
 * Return: Guest ulong value.
 */
target_ulong panda_get_retval(const CPUState *cpu) {
    CPUArchState *env = cpu_env((CPUState *)cpu);
#if defined(TARGET_I386)
    // EAX for x86.
    return env->regs[R_EAX];
#elif defined(TARGET_ARM)
    // X0 in AArch64 state, R0 on ARM.
#if defined(TARGET_AARCH64)
    if (is_a64(env)) {
        return env->xregs[0];
    }
#endif
    return env->regs[0];
#elif defined(TARGET_PPC)
    // R3 on PPC.
    return env->gpr[3];
#elif defined(TARGET_MIPS)
    // MIPS has 2 return registers v0 and v1. Here we choose v0.
    return env->active_tc.gpr[MIPS_V0];
#elif defined(TARGET_LOONGARCH)
    // LoongArch uses a0 for return value.
    return env->gpr[4];
#elif defined(TARGET_RISCV)
    // RISC-V uses a0 (x10) for return value
    return env->gpr[10];
#else
#error "panda_get_retval() not implemented for target architecture."
    return 0;
#endif
}

/* Through the guest-write API: logged while recording, refused where it can't be */
void panda_set_retval(CPUState *cpu, target_ulong value){
    panda_guest_set_retval(cpu, value);
}
#if defined(TARGET_AARCH64)
    #define GPR(x) env->xregs[x]
                          // ["XR", "X0", "X1", "X2", "X3", "X4", "X5", "X6", "X7"]
    target_ulong regs[] = {8, 0, 1, 2, 3, 4, 5, 6, 7};
#elif defined(TARGET_ARM) && !defined(TARGET_AARCH64)
    #define GPR(x) env->regs[(x)]
                          // ["R7", "R0", "R1", "R2", "R3", "R4", "R5"]
    target_ulong regs[] = {7, 0, 1, 2, 3, 4, 5};
#elif defined(TARGET_MIPS)
    #define GPR(x) env->active_tc.gpr[(x)]
                          // ["V0", "A0", "A1", "A2", "A3", "A4", "A5"]
    target_ulong regs[] = {2, 4, 5, 6, 7,
#if defined(TARGET_MIPS64)
        8, 9,
#endif
    };
#elif defined(TARGET_PPC)
    #define GPR(x) env->gpr[x]
                        // ['r0',  'r3',  'r4',    'r5',   'r6',   'r7',   'r8',    'r9']
    target_ulong regs[] = {0, 3, 4, 5, 6, 7, 8, 9};
#elif defined(TARGET_I386)
    #define GPR(x) env->regs[x]
#if defined(TARGET_X86_64)
                       // ['RAX',  'RDI',  'RSI',  'RDX',  'R10',  'R8',    'R9']
    target_ulong regs[] = {R_EAX, R_EDI, R_ESI, R_EDX, R_R10, R_R8, R_R9};
#else
                       // ["EAX",  "EBX",  "ECX",  "EDX",  "ESI",  "EDI",  "EBP"]
    target_ulong regs[] = {R_EAX, R_EBX, R_ECX, R_EDX, R_ESI, R_EDI, R_EBP};
#endif
#elif defined(TARGET_LOONGARCH)
    #define GPR(x) env->gpr[x]
                        // a7, a0    a1    a2    a3    a4    a5    a6
    target_ulong regs[] = {11, 4, 5, 6, 7, 8, 9, 10};
#elif defined(TARGET_RISCV)
    #define GPR(x) env->gpr[x]
                        // a7, a0    a1    a2    a3    a4    a5    a6
    target_ulong regs[] = {17, 10, 11, 12, 13, 14, 15, 16};

#endif


target_ulong panda_get_syscall_arg(CPUState *cpu, int arg){
     CPUArchState *env = cpu_env((CPUState *)cpu);
    if (arg < 0 || arg >= sizeof(regs) / sizeof(regs[0])) {
        printf("Error!!! Requested register %d. Target only has %ld registers available\n", arg, sizeof(regs) / sizeof(regs[0]));
        return 0;
    }
    return GPR(regs[arg]);
}

void panda_set_syscall_arg(CPUState *cpu, int arg, target_ulong value){
     CPUArchState *env = cpu_env((CPUState *)cpu);
    if (arg < 0 || arg >= sizeof(regs) / sizeof(regs[0])) {
        printf("Error!!! Requested register %d. Target only has %ld registers available\n", arg, sizeof(regs) / sizeof(regs[0]));
        return;
    }
    /* Through the guest-write API, as panda_set_retval */
    typeof(GPR(0)) field = value;
    panda_guest_write_env(cpu, (uint8_t *)&GPR(regs[arg]) - (uint8_t *)env,
                          &field, sizeof(field));
}