#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include <threads.h>

#include "panda/debug.h"
#include "panda/plugin.h"
#include "panda/common.h"
#include "translate-int.h"
#include "panda-proc-int.h"
#if defined(TARGET_ARM)
#include "target/arm/internals.h"
#endif
// #include "panda/plog-cc-bridge.h"

#if defined(TARGET_ARM) && defined(CONFIG_SOFTMMU) && defined(TARGET_LATER)
#include "target/arm/internals.h"
/* Return the exception level which controls this address translation regime */
// static inline uint32_t regime_el(CPUARMState *env, ARMMMUIdx mmu_idx)
// {
//     switch (mmu_idx) {
//     case ARMMMUIdx_S2NS:
//     case ARMMMUIdx_S1E2:
//         return 2;
//     case ARMMMUIdx_S1E3:
//         return 3;
//     case ARMMMUIdx_S1SE0:
//         return arm_el_is_aa64(env, 3) ? 1 : 3;
//     case ARMMMUIdx_S1SE1:
//     case ARMMMUIdx_S1NSE0:
//     case ARMMMUIdx_S1NSE1:
//     case ARMMMUIdx_S12NSE1:
//         return 1;
//     default:
//         printf("Unimplemented code for MMU_IDX: %d\n", mmu_idx);
//         g_assert_not_reached();
//     }
// }

/* Return the TCR controlling this translation regime */
// static inline TCR *regime_tcr(CPUARMState *env, ARMMMUIdx mmu_idx)
// {
//     if (mmu_idx == ARMMMUIdx_S2NS) {
//         return &env->cp15.vtcr_el2;
//     }
//     return &env->cp15.tcr_el[regime_el(env, mmu_idx)];
// }

/* Return the TTBR associated with this translation regime */
static inline uint64_t regime_ttbr(CPUARMState *env, ARMMMUIdx mmu_idx,
                                   int ttbrn)
{
    if (mmu_idx == ARMMMUIdx_E2) {
        return env->cp15.vttbr_el2;
    }
    if (ttbrn == 0) {
        return env->cp15.ttbr0_el[regime_el(env, mmu_idx)];
    } else {
        return env->cp15.ttbr1_el[regime_el(env, mmu_idx)];
    }
}



// ARM: stolen get_level1_table_address ()
// from target-arm/helper.c
bool arm_get_vaddr_table(CPUState *cpu, uint32_t *table, uint32_t address);
bool arm_get_vaddr_table(CPUState *cpu, uint32_t *table, uint32_t address)
{
    CPUARMState *env = cpu_env(cpu);
    ARMMMUIdx mmu_idx = cpu_mmu_index(cpu, false);

    /* For EL0 and EL1, TBI is controlled by stage 1's TCR, so convert
       * a stage 1+2 mmu index into the appropriate stage 1 mmu index.
       */
    if (mmu_idx == ARMMMUIdx_E10_0 || mmu_idx == ARMMMUIdx_E10_1) {
        mmu_idx += ARMMMUIdx_E10_0;
    }

    if (regime_using_lpae_format(env, mmu_idx)) {
        *table = regime_ttbr(env, mmu_idx, 0);
    } else {
        /* Note that we can only get here for an AArch32 PL0/PL1 lookup */
        uint64_t tcr = regime_tcr(env, mmu_idx);

        if (address & tcr->mask) {
            if (tcr->raw_tcr & TTBCR_PD1) {
                /* Translation table walk disabled for TTBR1 */
                return false;
            }
            *table = regime_ttbr(env, mmu_idx, 1) & 0xffffc000;
        } else {
            if (tcr->raw_tcr & TTBCR_PD0) {
                /* Translation table walk disabled for TTBR0 */
                return false;
            }
            *table = regime_ttbr(env, mmu_idx, 0) & tcr->base_mask;
        }
    }
    return true;
}
#endif

/*
 * The process identifier: panda_current_asid() and asid_changed.
 *
 * PANDA needs something that broadly identifies the running process. The hardware ASID field is
 * not it: kernels recycle ASIDs (arm64 and riscv by generation rollover, arm32 and mips from 8-bit
 * pools), arm64 Linux keeps the ASID in TTBR1 (TCR.A1) and leaves TTBR0's at 0, and a riscv CPU
 * may not implement ASIDs at all. The physical address of the process's top-level page table is
 * stable for the process's life and unique among live processes, and it is what OSI reports
 * (osi_isf: the physical address of mm->pgd). So, per architecture:
 *
 *   x86      CR3's page-table base: PCID (CR4.PCIDE), PWT/PCD and the NOFLUSH bit dropped (PAE
 *            without long mode keeps bits 31:5). KPTI gives each process two tables, 4 KiB apart
 *            in one 8 KiB allocation, and switches CR3 between them on every kernel entry and
 *            exit: once that is seen (x86_kpti_note), bit 12 is dropped too, so both fold to the
 *            kernel table's address (mm->pgd).
 *   arm64    TTBR0_EL1's base (TTBR0_EL2's in an EL2 host regime, E2H+TGE): ASID and CnP dropped.
 *   arm32    TTBR0's base (16 KiB >> TTBCR.N aligned; LPAE: ASID and CnP dropped).
 *   riscv    satp.PPN << 12, the root page table's address (ASID and MODE dropped).
 *   mips     EntryHi.ASID as last switched to: no register holds the page table (Linux keeps
 *            pgd_current in memory). The kernel also writes EntryHi to probe, write and invalidate
 *            TLB entries (with another mm's ASID, or ASID 0 in Linux's UNIQUE_ENTRYHI), then
 *            restores it; those writes set VPN2 too, and don't switch (mips_asid_switch).
 *   ppc      BookE/4xx: the PID register; 64-bit: PIDR (radix: the mm's context id; 0 under the
 *            hash MMU); 32-bit hash: SR0, whose VSID derives from the mm's context.
 *   loongarch CSR.ASID's 10-bit ASID, with the vCPU's index above it (cpu_index << 10 | ASID):
 *            Linux numbers ASIDs per CPU, so the same ASID is live on two CPUs at once for
 *            different processes. No register holds the page table's address (CSR.PGDL is
 *            written apart from the switch, and not by kernel threads).
 *
 * Where it falls short:
 *   - arm64: a context switch goes through the reserved (empty) TTBR0 table, so asid_changed
 *     fires twice per switch (old -> reserved -> new). Kernels with software PAN
 *     (CONFIG_ARM64_SW_TTBR0_PAN on a CPU without PAN, e.g. cortex-a57) run the kernel with the
 *     reserved table in TTBR0, so in kernel mode every process reads the same value. 52-bit PAs
 *     keep PA[51:48] in bits 5:2, so the value isn't the table's address. Kernel threads borrow
 *     the last process's tables (lazy TLB), on every arch.
 *   - x86: KPTI is recognized at its first switch (from a running guest that is the first
 *     syscall); until then, and after loading a snapshot taken in user mode under KPTI, a process
 *     in user mode reads its user table (bit 12 set). 32-bit PAE kernels with PTI aren't
 *     recognized. Windows' KVA shadow uses unrelated tables, so it gives two values per process.
 *   - mips: EntryHi.ASID is 8 bits (MMID-capable kernels use MemoryMapID instead), recycled by
 *     generation and per CPU: not unique. Linux gives a process a new ASID at every fork and
 *     at each generation rollover, so a saved value goes stale. It is good as a change signal;
 *     to identify a process, use OSI's process key.
 *   - loongarch: as mips, a process gets a new ASID at every fork (its own copy-on-write) and at
 *     each generation rollover, and another one on each CPU it runs on, so its identifier
 *     changes while it runs and when it migrates. TLBRD loads CSR.ASID without asid_changed.
 *   - ppc: no asid_changed call site. 64-bit hash MMU: 0 for every process.
 *   - riscv32: the address is truncated to 32 bits when the table is above 4 GiB.
 *   - Writes to registers that only select which table counts (TCR/TTBCR, HCR_EL2, CR4, EFER)
 *     don't fire asid_changed; operating systems set those once.
 * panda_current_asid_field() keeps the hardware ASID field for whoever wants it.
 */
#if defined(TARGET_I386)
static bool x86_kpti;

static uint64_t x86_cr3_base(CPUX86State *env, uint64_t cr3)
{
    if (env->hflags & HF_LMA_MASK) {
        cr3 &= 0x000ffffffffff000ULL;
    } else if (env->cr[4] & CR4_PAE_MASK) {
        cr3 &= 0xffffffe0ULL;
    } else {
        cr3 &= 0xfffff000ULL;
    }
    return x86_kpti ? cr3 & ~0x1000ULL : cr3;
}

/*
 * A CR3 write from @old_cr3 to @new_cr3. Under KPTI (long mode) a process's user table is its
 * kernel table + 4 KiB, and maps almost none of the kernel half (entries 256-511) that every kernel
 * table shares with init_mm. Two processes' tables that happen to be 4 KiB apart have the same
 * kernel half, so a switch between tables that differ only in bit 12 is KPTI's when their kernel
 * halves differ.
 */
static void x86_kpti_note(CPUState *cpu, uint64_t old_cr3, uint64_t new_cr3)
{
    CPUX86State *env = cpu_env(cpu);
    uint8_t a[2048], b[2048];

    if (likely(x86_kpti) || !(env->hflags & HF_LMA_MASK)) {
        return;
    }
    old_cr3 = x86_cr3_base(env, old_cr3);
    new_cr3 = x86_cr3_base(env, new_cr3);
    if ((old_cr3 ^ new_cr3) != 0x1000) {
        return;
    }
    if (panda_physical_memory_read(old_cr3 + 2048, a, sizeof(a)) != 0 ||
        panda_physical_memory_read(new_cr3 + 2048, b, sizeof(b)) != 0 ||
        memcmp(a, b, sizeof(a)) == 0) {
        return;
    }
    x86_kpti = true;
    fprintf(stderr, PANDA_MSG_FMT "KPTI: a process's user and kernel CR3 (bit 12) are one "
            "process to panda_current_asid\n", PANDA_CORE_NAME);
}
#endif

#if defined(TARGET_AARCH64)
/*
 * arm64 KPTI (CONFIG_UNMAP_KERNEL_AT_EL0): at EL0, TTBR1_EL1 holds the entry trampoline's table,
 * which maps nothing of the kernel but the trampoline; every kernel entry switches TTBR1_EL1 to
 * the kernel's table (swapper_pg_dir) and every return to EL0 switches it back. The last TTBR1_EL1
 * write that changed the table's base notes both bases; at EL0, while TTBR1_EL1 holds one of
 * them, the kernel's view walks the other (as x86 KPTI's walks the process's kernel table).
 * Until a kernel entry is seen (after loading a snapshot taken in user mode) nothing is known.
 */
static uint64_t arm64_ttbr1_old, arm64_ttbr1_new;

#define ARM64_TTB_BASE 0x0000fffffffffffeULL

/* A write over @old_val: TTBR1_EL1's when that is its value (TTBR0_EL1 never holds the same) */
static void arm64_kpti_note(CPUState *cpu, uint64_t old_val, uint64_t new_val)
{
    CPUARMState *env = cpu_env(cpu);

    if (old_val != env->cp15.ttbr1_el[1] || old_val == env->cp15.ttbr0_el[1] ||
        !((old_val ^ new_val) & ARM64_TTB_BASE)) {
        return;
    }
    qatomic_set(&arm64_ttbr1_old, old_val & ARM64_TTB_BASE);
    qatomic_set(&arm64_ttbr1_new, new_val & ARM64_TTB_BASE);
}

/* The kernel's TTBR1_EL1 table base while the CPU is at EL0 on the trampoline's, or 0 */
static uint64_t arm64_kpti_kernel_ttb(CPUARMState *env)
{
    uint64_t cur = env->cp15.ttbr1_el[1] & ARM64_TTB_BASE;
    uint64_t a = qatomic_read(&arm64_ttbr1_old), b = qatomic_read(&arm64_ttbr1_new);

    if (!is_a64(env) || arm_current_el(env) != 0 ||
        (env->cp15.hcr_el2 & (HCR_E2H | HCR_TGE)) == (HCR_E2H | HCR_TGE) || !a || !b) {
        return 0;
    }
    return cur == a ? b : cur == b ? a : 0;
}

/* A stage 1 walk of @va (in TTBR1's half) from the table at @ttb, with TCR_EL1's T1SZ and TG1
 * (little-endian descriptors, the EL1&0 regime) */
static bool arm64_walk_ttbr1(CPUARMState *env, uint64_t ttb, uint64_t va,
                             TranslateForDebugResult *res)
{
    uint64_t tcr = env->cp15.tcr_el[1];
    unsigned tg1 = extract64(tcr, 30, 2);
    unsigned g = tg1 == 1 ? 14 : tg1 == 3 ? 16 : 12;    /* 16, 64 or 4 KiB granule */
    unsigned stride = g - 3, inbits = 64 - extract64(tcr, 16, 6);
    int level = 4 - (int)((inbits - g + stride - 1) / stride);
    uint64_t table = ttb;

    if (inbits <= g || inbits > 52 || level < 0) {
        return false;
    }
    for (;; level++) {
        unsigned shift = g + stride * (3 - level);
        unsigned bits = MIN(stride, inbits - shift);
        uint64_t idx = (va >> shift) & ((1ULL << bits) - 1);
        uint8_t b[8];
        if (panda_physical_memory_read(table + idx * 8, b, 8) != 0) {
            return false;
        }
        uint64_t desc = ldq_le_p(b);
        if (!(desc & 1) || (level == 3 && !(desc & 2))) {
            return false;
        }
        if (level == 3 || !(desc & 2)) {            /* a page, or a block */
            uint64_t mask = (1ULL << shift) - 1;
            res->physaddr = (desc & 0x0000ffffffffffffULL & ~mask) | (va & mask);
            res->attrs = MEMTXATTRS_UNSPECIFIED;
            res->lg_page_size = shift;
            return true;
        }
        table = desc & 0x0000ffffffffffffULL & ~((1ULL << g) - 1);
    }
}
#endif

/*
 * A guest virtual page's translation, for an analysis read or write (@access false) or for the
 * CPU's own access to it (@access true: the plugin helpers' physical address before the access).
 *
 * cpu_translate_for_debug_kernel walks as the guest's kernel would: the supervisor's regime with
 * the current tables, without the checks that depend on privilege, whatever the CPU's privilege
 * is. Privilege only decides whether an address translates, not where to, so that view answers
 * wherever the CPU's does, with the same address, and more: a callback in user mode reads kernel
 * memory (MIPS segments, LoongArch's direct-map windows, RISC-V and PowerPC supervisor pages,
 * arm64 E0PD), one in the kernel reads user memory that a user-access control blocks (RISC-V SUM,
 * PowerPC radix KUAP). Where the CPU doesn't translate at all (RISC-V M-mode, PowerPC real mode)
 * the two differ, and the kernel's view is the one a virtual address means. An analysis read
 * takes it first, then the CPU's (for an address the kernel doesn't map, e.g. firmware's own in
 * M-mode); the CPU's own access takes the CPU's first. On x86, where privilege changes no debug
 * walk, the kernel's view under KPTI is the process's kernel table (CR3 bit 12 clear): its user
 * table maps no kernel data. Likewise on arm64 under KPTI at EL0, where TTBR1_EL1 holds the entry
 * trampoline's table: the kernel's table, noted at the last switch (arm64_kpti_note). Nothing here changes the CPU's state, and the kernel's view doesn't
 * depend on the CPU's privilege, so another thread may translate while the CPU runs and changes
 * level.
 */
bool panda_translate_page(CPUState *cpu, vaddr page, TranslateForDebugResult *res, bool access)
{
    bool ok = access
        ? cpu_translate_for_debug(cpu, page, res) || cpu_translate_for_debug_kernel(cpu, page, res)
        : cpu_translate_for_debug_kernel(cpu, page, res) || cpu_translate_for_debug(cpu, page, res);

    if (ok) {
        return true;
    }
#if defined(TARGET_I386)
    CPUX86State *env = cpu_env(cpu);
    uint64_t cr3 = env->cr[3];

    if (x86_kpti && (env->hflags & HF_LMA_MASK) && (cr3 & 0x1000)) {
        return x86_cpu_translate_for_debug_cr3(cpu, cr3 & ~0x1000ULL, page, res);
    }
#endif
#if defined(TARGET_AARCH64)
    CPUARMState *env = cpu_env(cpu);
    uint64_t ttb;

    if (extract64(page, 55, 1) && (ttb = arm64_kpti_kernel_ttb(env)) != 0) {
        return arm64_walk_ttbr1(env, ttb, page, res);
    }
#endif
    return false;
}

/*
 * The TLB indexes of @cpu whose entries map a virtual address where panda_translate_page's
 * kernel view does (for an analysis read): those of the current translation regime, whose user
 * and supervisor sides use the same tables, on the targets where privilege only decides whether
 * an address translates. A TLB holds what the CPU's walks found and is flushed when the guest
 * changes its tables or their roots, so a hit in one of these is the walk's answer without the
 * walk. 0 where that isn't known to hold: the other targets (RISC-V M-mode and PowerPC real
 * mode translate nothing, MIPS user mode has no kernel segments), x86 in SMM or in a nested
 * guest, M-profile and EL2 Arm.
 */
uint32_t panda_view_mmu_mask(CPUState *cpu)
{
#if defined(TARGET_I386)
    CPUX86State *env = cpu_env(cpu);

    if (env->hflags & (HF_SMM_MASK | HF_GUEST_MASK)) {
        return 0;
    }
    /*
     * In long mode the kernel runs 64-bit code and user code either (USER32: a compatibility-
     * mode process); otherwise every index is a 32-bit one (x86_mmu_index_pl). The others can
     * only miss.
     */
    if (env->hflags & HF_LMA_MASK) {
        return (1u << MMU_KSMAP64_IDX) | (1u << MMU_KNOSMAP64_IDX) | (1u << MMU_USER64_IDX) |
               (1u << MMU_USER32_IDX);
    }
    return (1u << MMU_KSMAP32_IDX) | (1u << MMU_USER32_IDX) | (1u << MMU_KNOSMAP32_IDX);
#elif defined(TARGET_ARM)
    CPUARMState *env = cpu_env(cpu);
    static const ARMMMUIdx regimes[][3] = {
        { ARMMMUIdx_E10_0, ARMMMUIdx_E10_1, ARMMMUIdx_E10_1_PAN },
        { ARMMMUIdx_E20_0, ARMMMUIdx_E20_2, ARMMMUIdx_E20_2_PAN },
        { ARMMMUIdx_E30_0, ARMMMUIdx_E3, ARMMMUIdx_E30_3_PAN },
    };
    ARMMMUIdx cur = arm_mmu_idx(env);

    for (int r = 0; r < ARRAY_SIZE(regimes); r++) {
        for (int i = 0; i < 3; i++) {
            if (regimes[r][i] == cur) {
                return (1u << arm_to_core_mmu_idx(regimes[r][0])) |
                       (1u << arm_to_core_mmu_idx(regimes[r][1])) |
                       (1u << arm_to_core_mmu_idx(regimes[r][2]));
            }
        }
    }
    return 0;
#else
    return 0;
#endif
}

#if defined(TARGET_ARM)
/* The EL whose TTBRs map EL0 and the kernel: 2 in an EL2 host regime (VHE: E2H and TGE). */
static inline int arm_os_el(CPUARMState *env)
{
    return (env->cp15.hcr_el2 & (HCR_E2H | HCR_TGE)) == (HCR_E2H | HCR_TGE) ? 2 : 1;
}

static inline bool arm_a32_secure(CPUARMState *env)
{
    return arm_is_secure(env) && !arm_el_is_aa64(env, 3);
}
#endif

/* Notes a guest write of @new_val over @old_val to a register panda_current_asid reads (before
 * the identifiers are compared). */
void panda_asid_note_write(CPUState *cpu, uint64_t old_val, uint64_t new_val)
{
#if defined(TARGET_I386)
    x86_kpti_note(cpu, old_val, new_val);
#endif
#if defined(TARGET_AARCH64)
    arm64_kpti_note(cpu, old_val, new_val);
#endif
}

#if defined(TARGET_MIPS)
/*
 * mips: the ASID each vCPU last switched to, by cpu_index (vCPUs past the table read EntryHi's).
 * A switch writes the ASID alone (Linux: write_c0_entryhi(cpu_asid(cpu, next)) in switch_mm and
 * when an mm gets a new ASID). TLB maintenance writes an address in VPN2 with the ASID it works
 * on (local_flush_tlb_page/range, __update_tlb), or an invalid unique address (UNIQUE_ENTRYHI,
 * ASID 0), and restores the saved EntryHi after: neither is a switch. Only TLB entries' VPN2
 * matters to those writes, and user page 0 is never mapped (mmap_min_addr), so a write with
 * VPN2 = 0 is a switch. TLB refills and tlbr change EntryHi without a write, and don't switch.
 */
#define MIPS_ASID_CPUS 256
static uint32_t mips_asid[MIPS_ASID_CPUS];

static bool mips_asid_switch(CPUMIPSState *env, uint64_t val)
{
    return !(val & ~(uint64_t)env->CP0_EntryHi_ASID_mask);
}

static target_ulong mips_current_asid(CPUState *cpu)
{
    CPUMIPSState *env = cpu_env(cpu);
    if ((unsigned)cpu->cpu_index < MIPS_ASID_CPUS) {
        return mips_asid[cpu->cpu_index];
    }
    return env->CP0_EntryHi & env->CP0_EntryHi_ASID_mask;
}
#endif

bool panda_asid_write_id(CPUState *cpu, uint64_t val, uint64_t *id)
{
#if defined(TARGET_MIPS)
    CPUMIPSState *env = cpu_env(cpu);
    if ((unsigned)cpu->cpu_index < MIPS_ASID_CPUS) {
        *id = mips_asid_switch(env, val) ? val & env->CP0_EntryHi_ASID_mask
                                         : mips_current_asid(cpu);
        return true;
    }
#endif
    return false;
}

void panda_asid_written(CPUState *cpu, uint64_t val)
{
#if defined(TARGET_MIPS)
    CPUMIPSState *env = cpu_env(cpu);
    if ((unsigned)cpu->cpu_index < MIPS_ASID_CPUS && mips_asid_switch(env, val)) {
        mips_asid[cpu->cpu_index] = val & env->CP0_EntryHi_ASID_mask;
    }
#endif
}

/* A snapshot was loaded: whether its guest uses KPTI is decided again. It may be another guest,
 * and one saved in user mode is on its user table (bit 12) until its next kernel entry: probe
 * that table against the kernel one 4 KiB below. A snapshot saved in kernel mode reads its kernel
 * table, which is the identifier either way; KPTI is then recognized at the next switch. */
/* The CPUs' state was loaded (a snapshot, or panda_fast_restore's devices): mips takes each
 * vCPU's switched-to ASID from EntryHi (a snapshot isn't taken mid-maintenance: the kernel does
 * it with interrupts off). */
void panda_asid_after_restore(void)
{
    panda_proc_filter_restored();   /* every vCPU's process is evaluated again */
#if defined(TARGET_MIPS)
    CPUState *c;
    CPU_FOREACH(c) {
        if ((unsigned)c->cpu_index < MIPS_ASID_CPUS) {
            CPUMIPSState *e = cpu_env(c);
            mips_asid[c->cpu_index] = e->CP0_EntryHi & e->CP0_EntryHi_ASID_mask;
        }
    }
#endif
}

void panda_asid_after_loadvm(CPUState *cpu)
{
    panda_asid_after_restore();
#if defined(TARGET_I386)
    if (cpu == NULL) {
        return;
    }
    CPUX86State *env = cpu_env(cpu);
    x86_kpti = false;
    if ((env->hflags & HF_LMA_MASK) && (env->cr[3] & 0x1000)) {
        x86_kpti_note(cpu, env->cr[3] & ~0x1000ULL, env->cr[3]);
    }
#endif
}

/**
 * panda_current_asid() - The current process's identifier.
 * @cpu: Pointer to cpu state.
 *
 * See the comment above: the top-level page table's physical address where the architecture has
 * a register for it (x86 CR3, arm TTBR0, riscv satp), else the hardware ASID. asid_changed passes
 * its old and new values.
 *
 * Return: the identifier.
 */
target_ulong panda_current_asid(CPUState *cpu) {
#ifdef CONFIG_SOFTMMU
  #if defined(TARGET_I386)
    CPUX86State *env = cpu_env(cpu);
    return x86_cr3_base(env, env->cr[3]);
  #elif defined(TARGET_ARM)
    CPUARMState *env = cpu_env(cpu);
    if (arm_el_is_aa64(env, 1)) {
        return env->cp15.ttbr0_el[arm_os_el(env)] & 0x0000fffffffffffeULL;
    }
    bool sec = arm_a32_secure(env);
    uint64_t ttbr0 = sec ? env->cp15.ttbr0_s : env->cp15.ttbr0_ns;
    uint64_t ttbcr = env->cp15.tcr_el[sec ? 3 : 1];
    if (ttbcr & TTBCR_EAE) {
        return ttbr0 & 0x000000fffffffffeULL;
    }
    return ttbr0 & 0xffffffffULL & ~((1ULL << (14 - (ttbcr & 7))) - 1);
  #elif defined(TARGET_PPC)
    CPUPPCState *env = cpu_env(cpu);
    switch (env->mmu_model) {
    case POWERPC_MMU_BOOKE:
    case POWERPC_MMU_BOOKE206:
        return env->spr[SPR_BOOKE_PID];
    case POWERPC_MMU_SOFT_4xx:
        return env->spr[SPR_40x_PID];
    default:
        if (mmu_is_64bit(env->mmu_model)) {
            return env->spr[SPR_BOOKS_PID];
        }
        return env->sr[0];
    }
  #elif defined(TARGET_MIPS)
    return mips_current_asid(cpu);
  #elif defined(TARGET_RISCV)
    CPURISCVState *env = cpu_env(cpu);
    if (riscv_cpu_mxl(env) == MXL_RV32) {
        return (target_ulong)((env->satp & 0x3fffffULL) << 12);
    }
    return (target_ulong)((env->satp & ((1ULL << 44) - 1)) << 12);
  #elif defined(TARGET_LOONGARCH)
    CPUArchState *env = cpu_env(cpu);
    /* Linux's ASIDs are per CPU: the vCPU's index above CSR.ASID's 10-bit field */
    return ((target_ulong)cpu->cpu_index << 10) | (env_sys(env)->CSR_ASID & 0x3ff);
  #else
  #error "panda_current_asid() not implemented for target architecture."
    return 0;
  #endif
#else
  return 0;
#endif
}

/**
 * panda_current_asid_field() - The hardware address-space id field.
 * @cpu: Pointer to cpu state.
 *
 * x86: the PCID (0 without CR4.PCIDE); arm64: the ASID from TTBR1 or TTBR0 (TCR.A1), 8 or 16 bits
 * (TCR.AS); arm32: CONTEXTIDR's ASID (LPAE: the TTBR's, per TTBCR.A1); riscv: satp.ASID; mips:
 * EntryHi.ASID; ppc: the PID register (0 on 32-bit hash MMUs); loongarch: CSR.ASID. Guests
 * recycle these, so they are not process identifiers (panda_current_asid is).
 */
target_ulong panda_current_asid_field(CPUState *cpu) {
#ifdef CONFIG_SOFTMMU
  #if defined(TARGET_I386)
    CPUX86State *env = cpu_env(cpu);
    return (env->cr[4] & CR4_PCIDE_MASK) ? env->cr[3] & 0xfff : 0;
  #elif defined(TARGET_ARM)
    CPUARMState *env = cpu_env(cpu);
    if (arm_el_is_aa64(env, 1)) {
        int el = arm_os_el(env);
        uint64_t tcr = env->cp15.tcr_el[el];
        uint64_t ttbr = (tcr & TTBCR_A1) ? env->cp15.ttbr1_el[el] : env->cp15.ttbr0_el[el];
        return extract64(ttbr, 48, (tcr & (1ULL << 36)) ? 16 : 8);
    }
    bool sec = arm_a32_secure(env);
    uint64_t ttbcr = env->cp15.tcr_el[sec ? 3 : 1];
    if (ttbcr & TTBCR_EAE) {
        uint64_t ttbr = (ttbcr & TTBCR_A1) ? (sec ? env->cp15.ttbr1_s : env->cp15.ttbr1_ns)
                                           : (sec ? env->cp15.ttbr0_s : env->cp15.ttbr0_ns);
        return extract64(ttbr, 48, 8);
    }
    return (sec ? env->cp15.contextidr_s : env->cp15.contextidr_ns) & 0xff;
  #elif defined(TARGET_PPC)
    CPUPPCState *env = cpu_env(cpu);
    switch (env->mmu_model) {
    case POWERPC_MMU_BOOKE:
    case POWERPC_MMU_BOOKE206:
        return env->spr[SPR_BOOKE_PID];
    case POWERPC_MMU_SOFT_4xx:
        return env->spr[SPR_40x_PID];
    default:
        return mmu_is_64bit(env->mmu_model) ? env->spr[SPR_BOOKS_PID] : 0;
    }
  #elif defined(TARGET_MIPS)
    CPUMIPSState *env = cpu_env(cpu);
    return (env->CP0_EntryHi & env->CP0_EntryHi_ASID_mask);
  #elif defined(TARGET_RISCV)
    CPURISCVState *env = cpu_env(cpu);
    if (riscv_cpu_mxl(env) == MXL_RV32) {
        return (env->satp >> 22) & 0x1ff;
    }
    return (env->satp >> 44) & 0xffff;
  #elif defined(TARGET_LOONGARCH)
    CPUArchState *env = cpu_env(cpu);
    return (env_sys(env)->CSR_ASID & 0x3ff);
  #else
  #error "panda_current_asid_field() not implemented for target architecture."
    return 0;
  #endif
#else
  return 0;
#endif
}

/**
 * panda_current_pc() - Get current program counter.
 * @cpu: Cpu state.
 *
 * Note that Qemu typically only updates the pc after executing each
 * basic block of code. If you want this value to be more accurate,
 * you will have to call panda_enable_precise_pc.
 * 
 * Return: Program counter is returned.
 */
target_ulong panda_current_pc(CPUState *cpu) {
    if (cpu == NULL) {
        return 0;
    }
    return cpu->cc->get_pc(cpu);
}

/**
 * @brief Wrapper around QEMU's disassembly function.
 */
void panda_disas(FILE *out, void *code, unsigned long size) {
    disas(out, code, size);
}

// regular expressions used to validate the -os option
const char * valid_os_re[] = {
    "windows[-_]32[-_]xpsp[23]",
    "windows[-_]32[-_]2000",
    "windows[-_]32[-_]7sp[01]",
    "windows[-_]64[-_]7sp[01]",
    "linux[-_]32[-_].+",
    "linux[-_]64[-_].+",
    "freebsd[-_]32[-_].+",
    "freebsd[-_]64[-_].+",
    NULL
};

gchar *panda_os_name = NULL;                // the full name of the os, as provided by the user
gchar *panda_os_family = NULL;              // parsed os family
gchar *panda_os_variant = NULL;             // parsed os variant
uint32_t panda_os_bits = 0;                 // parsed os bits
PandaOsFamily panda_os_familyno = OS_UNKNOWN; // numeric identifier for family

void panda_set_os_name(char *os_name) {
    // validate os_name before parsing its components
    bool os_supported = false;
    const gchar **os_re;
    for (os_re=valid_os_re; *os_re != NULL; os_re++) {
        if (g_regex_match_simple(*os_re, os_name, 0, 0)) {
            os_supported = true;
            break;
        }
    }
    assert(os_supported);

    // set os name and split it
    panda_os_name = g_strdup(os_name);
    gchar **osparts = g_strsplit_set(panda_os_name, "-_", 3);

    // set os type
    if (0 == g_ascii_strncasecmp("windows", osparts[0], strlen("windows"))) { panda_os_familyno = OS_WINDOWS; }
    else if (0 == g_ascii_strncasecmp("linux", osparts[0], strlen("linux"))) { panda_os_familyno = OS_LINUX; }
    else if (0 == g_ascii_strncasecmp("freebsd", osparts[0], strlen("freebsd"))) { panda_os_familyno = OS_FREEBSD; }
    else { panda_os_familyno = OS_UNKNOWN; }

    // set os bits
    if (0 == g_ascii_strncasecmp("32", osparts[1], strlen("32"))) { panda_os_bits = 32; }
    else if (0 == g_ascii_strncasecmp("64", osparts[1], strlen("64"))) { panda_os_bits = 64; }
    else { panda_os_bits = 0; }

    // set os family and variant
    // These values are not used here, but are available to other plugins.
    // E.g. osi_linux uses panda_os_variant to load the appropriate kernel
    // profile from kernelinfo.conf at runtime.
    panda_os_family = g_strdup(osparts[0]);
    panda_os_variant = g_strdup(osparts[2]);

    // abort for invalid os type/bits
    assert (!(panda_os_familyno == OS_UNKNOWN));
    assert (panda_os_bits != 0);
    g_strfreev(osparts);

    fprintf(stderr, PANDA_MSG_FMT "os_familyno=%d bits=%d os_details=%s\n", PANDA_CORE_NAME, panda_os_familyno, panda_os_bits, panda_os_variant);
}

void panda_cleanup(void) {
    // PANDA: unload plugins
    panda_unload_plugins();
    // if (pandalog) {
        // pandalog_cc_close();
    // }
}

#ifdef NO_INCLUDE
/* Board-agnostic search for RAM memory region */
MemoryRegion* panda_find_ram(void) {

    Int128 curr_max = 0;
    MemoryRegion *ram = NULL;   // Sentinel, deref segfault
    MemoryRegion *sys_mem = get_system_memory();
    MemoryRegion *mr_check;
    MemoryRegion *mr_iter;

    // Largest top-level subregion marked as random access memory, accounting for possible aliases
    QTAILQ_FOREACH(mr_iter, &(sys_mem->subregions), subregions_link) {

        mr_check = mr_iter;

        if (mr_iter->alias && (mr_iter->alias->size > mr_iter->size)) {
           mr_check = mr_iter->alias;
        }

        if (memory_region_is_ram(mr_check) && (mr_check->size > curr_max)) {
            curr_max = mr_check->size;
            ram = mr_check;
        }
    }

    return ram;
}

/**
 * panda_find_max_ram_address() - Get max guest ram address.
 *
 * Computes the maximum address of guest system memory that maps to
 * RAM.
 * 
 * Return: The max ram address is returned.
 */
/* Return the max address of system memory that maps to RAM. */
Int128 panda_find_max_ram_address(void) {
  Int128 curr_max = 0;
  Int128 mr_check_max;

  MemoryRegion *sys_mem = get_system_memory();
  MemoryRegion *mr_check;
  MemoryRegion *mr_iter;

  QTAILQ_FOREACH(mr_iter, &(sys_mem->subregions), subregions_link) {
    mr_check = mr_iter;

    // if this region is a RAM region OR is aliased to a RAM region, check the max address
    if ((mr_iter->alias && memory_region_is_ram(mr_iter->alias)) || memory_region_is_ram(mr_check)) {
      mr_check_max = mr_check->addr + memory_region_size(mr_check);
    } else {
      mr_check_max = 0;
    }

    if (mr_check_max > curr_max) {
      curr_max = mr_check_max;
    }
  }

  return curr_max;
}
#endif

/* vim:set shiftwidth=4 ts=4 sts=4 et: */
