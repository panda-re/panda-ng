/* PANDABEGINCOMMENT
 *
 * This work is licensed under the terms of the GNU GPL, version 2.
 * See the COPYING file in the top-level directory.
 *
PANDAENDCOMMENT */
/*
 * linux_task: the engine's task locator (panda/task-locator.h) for Linux guests.
 *
 * It says where a Linux kernel keeps the running task, per target, without a kernel profile: the
 * task key system-call pairing reads at the user/kernel boundary, and on MIPS the running task's
 * thread_info in any mode (panda_task_current). It registers only when the OS (-os) is Linux.
 * Registering stores a pointer: the scans below run at the first query, once, and nothing runs
 * per block.
 */

#include <atomic>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <map>
#include <mutex>
#include <tuple>
#include <utility>
#include <vector>

#include "panda.h"
#include "panda/task-locator.h"

extern "C" {
bool init_plugin(void *);
void uninit_plugin(void *);
#include "linux_task_int_fns.h"
}

/* The kernel text scans run so far (ppc64 and MIPS; tests) */
static std::atomic<uint64_t> linux_task_nscans{0};

uint64_t linux_task_scans(void)
{
    return linux_task_nscans.load(std::memory_order_relaxed);
}

#if defined(TARGET_X86_64)
/*
 * Linux x86_64's task key: the per-CPU word the kernel loads its stack pointer from at
 * entry_SYSCALL_64 (pcpu_hot.top_of_stack, cpu_current_top_of_stack, or TSS.sp1 on older
 * kernels): the running task's kernel stack. Its offset from KERNEL_GS_BASE is read from the
 * entry code at LSTAR (a gs-relative load into RSP); the word's physical address comes from the
 * kernel's page tables, which under KPTI are the 4 KiB below the user ones.
 */
static bool x86_walk(uint64_t root, uint64_t va, bool la57, uint64_t *pa)
{
    static const uint64_t ADDR = 0x000ffffffffff000ull;
    int levels = la57 ? 5 : 4;
    uint64_t table = root & ADDR, e = 0;

    for (int l = levels - 1; l >= 0; l--) {
        unsigned idx = (va >> (12 + 9 * l)) & 0x1ff;

        if (panda_physical_memory_read(table + idx * 8, (uint8_t *)&e, 8) != 0 || !(e & 1)) {
            return false;
        }
        if ((l == 2 || l == 1) && (e & 0x80)) {         /* a 1 GiB or 2 MiB page */
            uint64_t size = 1ull << (12 + 9 * l);
            *pa = (e & ADDR & ~(size - 1)) | (va & (size - 1));
            return true;
        }
        table = e & ADDR;
    }
    *pa = table | (va & 0xfff);
    return true;
}

static uint64_t x86_task_word(void *opaque, CPUState *cpu, uint64_t base)
{
    CPUArchState *env = (CPUArchState *)panda_cpu_env(cpu);
    uint8_t code[160];
    int64_t off = 0;
    bool found = false;
    uint64_t va, pa, cr3 = env->cr[3];
    bool la57 = env->cr[4] & (1ull << 12);

    if (!env->lstar || panda_virtual_memory_read(cpu, env->lstar, code, sizeof(code)) != 0) {
        return 0;
    }
    for (unsigned i = 0; i + 9 <= sizeof(code) && !found; i++) {
        int32_t d;

        /* mov %gs:disp32, %rsp: 65 48 8b 24 25 disp32 */
        if (code[i] == 0x65 && code[i + 1] == 0x48 && code[i + 2] == 0x8b &&
            code[i + 3] == 0x24 && code[i + 4] == 0x25) {
            memcpy(&d, &code[i + 5], 4);
            off = d;
            found = true;
        /* mov %gs:disp32(%rip), %rsp: 65 48 8b 25 rel32 */
        } else if (code[i] == 0x65 && code[i + 1] == 0x48 && code[i + 2] == 0x8b &&
                   code[i + 3] == 0x25) {
            memcpy(&d, &code[i + 4], 4);
            off = (int64_t)(env->lstar + i + 8) + d;
            found = true;
        }
    }
    if (!found) {
        return 0;
    }
    va = base + off;
    if (x86_walk(cr3, va, la57, &pa) || ((cr3 & 0x1000) && x86_walk(cr3 & ~0x1000ull, va, la57, &pa))) {
        return pa;
    }
    return 0;
}
#endif

#if defined(TARGET_I386) && !defined(TARGET_X86_64)
/*
 * Linux i386's task key: the TSS's word that holds the running task's kernel stack top, at TR's
 * base. Since 4.19 that is sp1 (+12): sp0 is the CPU's entry stack, next to the TSS in its
 * cpu_entry_area; before, sp0 (+4). The TSS is mapped in every page table (the entry needs it
 * under PTI too), so the current one translates it.
 */
static uint64_t i386_tss_word(void *opaque, CPUState *cpu, uint64_t base)
{
    uint32_t sp0 = 0, d;
    hwaddr pa;

    if (!base || panda_virtual_memory_read(cpu, base + 4, (uint8_t *)&sp0, 4) != 0) {
        return 0;
    }
    d = sp0 > base ? sp0 - (uint32_t)base : (uint32_t)base - sp0;
    pa = panda_virt_to_phys(cpu, base + (d < 0x10000 ? 12 : 4));
    return pa == (hwaddr)-1 ? 0 : pa;
}
#endif

#if defined(TARGET_PPC64)
/*
 * Linux ppc64's task key: the PACA's kstack (the running task's kernel stack pointer), at an
 * offset from SPRG1 (the PACA's address) that depends on the kernel's version and configuration.
 * The offset is read from the system call entry, which loads the stack pointer from it: "mr
 * r10,r1" then "ld r1,PACAKSAVE(r13)" in system_call_common (and system_call_vectored), found by
 * scanning the kernel's text (at physical 0) once. The PACA is in the linear map.
 */
static std::atomic<int64_t> ppc64_kstack_off{INT64_MIN};

static int64_t ppc64_find_kstack(CPUState *cpu)
{
    CPUArchState *env = (CPUArchState *)panda_cpu_env(cpu);
    bool le = env->msr & 1;
    std::vector<uint8_t> buf(1 << 16);
    std::map<int64_t, unsigned> seen;
    uint32_t prev[3] = {};
    int64_t best = -1;

    linux_task_nscans.fetch_add(1, std::memory_order_relaxed);

    /* every entry path loads its stack so (the exception vectors also load other PACA fields
     * after "mr r10, r1"): the most frequent offset */
    for (uint64_t pa = 0; pa < (64ull << 20); pa += buf.size()) {
        if (panda_physical_memory_read(pa, buf.data(), buf.size()) != 0) {
            break;
        }
        for (size_t i = 0; i < buf.size(); i += 4) {
            const uint8_t *b = &buf[i];
            uint32_t w = le ? (uint32_t)b[0] | b[1] << 8 | b[2] << 16 | (uint32_t)b[3] << 24
                            : (uint32_t)b[3] | b[2] << 8 | b[1] << 16 | (uint32_t)b[0] << 24;

            /* ld r1, d(r13) just after mr r10, r1 */
            if ((w & 0xffff0003) == 0xe82d0000 &&
                (prev[0] == 0x7c2a0b78 || prev[1] == 0x7c2a0b78 || prev[2] == 0x7c2a0b78)) {
                seen[(int16_t)(w & 0xfffc)]++;
            }
            prev[2] = prev[1];
            prev[1] = prev[0];
            prev[0] = w;
        }
    }
    for (auto &kv : seen) {
        if (kv.first > 0 && (best < 0 || kv.second > seen[best])) {
            best = kv.first;
        }
    }
    return best;
}

static uint64_t ppc64_paca_word(void *opaque, CPUState *cpu, uint64_t base)
{
    int64_t off = ppc64_kstack_off.load(std::memory_order_relaxed);

    if ((base >> 60) != 0xc) {
        return 0;                           /* not the linear map yet (early boot) */
    }
    if (off == INT64_MIN) {
        off = ppc64_find_kstack(cpu);
        ppc64_kstack_off.store(off, std::memory_order_relaxed);
    }
    return off < 0 ? 0 : (base + off) & 0x0fffffffffffffffull;
}
#endif

#if defined(TARGET_MIPS)
/*
 * Linux MIPS's task key: kernelsp[cpu], the running task's kernel stack top, which every exception
 * entry loads (get_saved_sp): "(d)mfc0 k0, Context or XContext; lui k1, %hi(kernelsp); (d)srl k0,
 * k0, n; (d)addu k1, k1, k0; lw/ld sp, %lo(kernelsp)(k1)". The array's address, the register and
 * the shift are read from that sequence in the kernel's text (scanned once, at physical 0-64 MiB);
 * the CPU's index is that register shifted. kernelsp is in KSEG0/CKSEG0. A uniprocessor kernel
 * (CONFIG_SMP=n) has a single kernelsp and loads it without an index: "lui k1, %hi(kernelsp);
 * [move k0, sp;] lw/ld sp or k1, %lo(kernelsp)(k1)". That form is used only when the SMP form is
 * absent from the text, and a match counts only when the same exception entry then sets $28 from
 * sp with the kernel's _THREAD_MASK (below) within MIPS_KSP_UP_WINDOW instructions. (Both have
 * irq_stack[cpu] indexed like the SMP form, loaded into another register than sp or k1: not
 * counted.)
 */
struct MipsKsp {
    uint64_t pa;                            /* kernelsp's physical address; 0: not found */
    unsigned reg, shift;                    /* CP0 4 (Context) or 20 (XContext), >> shift;
                                             * reg 0: uniprocessor, no index */
    uint32_t tmask;                         /* _THREAD_MASK (THREAD_SIZE - 1); 0: not found */
};
static std::atomic<int> mips_ksp_state{0};  /* 0 not scanned, 2 scanned */
static std::atomic<bool> mips_ksp_found{false}; /* the last scan found kernelsp and the mask */
static MipsKsp mips_ksp;
static std::mutex mips_ksp_lock;
static uint64_t mips_ksp_misses, mips_ksp_next_scan = 1;
/* SAVE_SOME's "ori $28, sp, _THREAD_MASK" follows get_saved_sp's load by 24 to 26 instructions in
 * Linux 6.13's 32- and 64-bit kernels */
static constexpr uint64_t MIPS_KSP_UP_WINDOW = 64;

static MipsKsp mips_find_kernelsp(void)
{
    std::vector<uint8_t> buf(1 << 16);
    std::map<std::tuple<uint64_t, unsigned, unsigned>, unsigned> seen;
    std::map<std::pair<uint64_t, uint32_t>, unsigned> up_seen;   /* (kernelsp, its entry's mask) */
    std::vector<std::pair<uint64_t, uint64_t>> up_pending;      /* (word index, kernelsp) */
    std::map<uint32_t, unsigned> masks;
    uint32_t w[8] = {};
    MipsKsp best = {};
    unsigned n = 0;
    uint64_t pos = 0;

    linux_task_nscans.fetch_add(1, std::memory_order_relaxed);
    for (uint64_t pa = 0; pa < (64ull << 20); pa += buf.size()) {
        if (panda_physical_memory_read(pa, buf.data(), buf.size()) != 0) {
            break;
        }
        for (size_t i = 0; i < buf.size(); i += 4, pos++) {
            const uint8_t *b = &buf[i];
            memmove(w, w + 1, 7 * sizeof(w[0]));
            w[7] = TARGET_BIG_ENDIAN ? (uint32_t)b[3] | b[2] << 8 | b[1] << 16 | (uint32_t)b[0] << 24
                                     : (uint32_t)b[0] | b[1] << 8 | b[2] << 16 | (uint32_t)b[3] << 24;
            /* every exception entry (SAVE_SOME) points $28 at the task's thread_info, at the
             * base of its kernel stack: "ori $28, sp, _THREAD_MASK; xori $28, _THREAD_MASK" */
            if ((w[6] & 0xffff0000) == 0x37bc0000 && (w[7] & 0xffff0000) == 0x3b9c0000 &&
                (w[6] & 0xffff) == (w[7] & 0xffff) && ((w[6] + 1) & w[6] & 0xffff) == 0) {
                masks[w[6] & 0xffff]++;
                for (auto &c : up_pending) {
                    if (pos - 1 - c.first <= MIPS_KSP_UP_WINDOW) {
                        up_seen[{c.second, w[6] & 0xffff}]++;
                    }
                }
                up_pending.clear();
            }
            /* uniprocessor: the load of sp or k1 at w[7], off k1, after "lui k1, hi" at w[6], or
             * at w[5] with "move k0, sp" (or, addu or daddu) at w[6] */
            if ((w[7] >> 26 == 0x23 || w[7] >> 26 == 0x37) && ((w[7] >> 21) & 31) == 27 &&
                (((w[7] >> 16) & 31) == 29 || ((w[7] >> 16) & 31) == 27)) {
                uint32_t lui = 0;
                if ((w[6] & 0xffff0000) == 0x3c1b0000) {
                    lui = w[6];
                } else if ((w[5] & 0xffff0000) == 0x3c1b0000 &&
                           (w[6] == 0x03a0d025 || w[6] == 0x03a0d021 || w[6] == 0x03a0d02d)) {
                    lui = w[5];
                }
                if (lui) {
                    int64_t va = (int32_t)((lui & 0xffff) << 16) + (int16_t)(w[7] & 0xffff);
                    while (!up_pending.empty() &&
                           pos - up_pending.front().first > MIPS_KSP_UP_WINDOW) {
                        up_pending.erase(up_pending.begin());
                    }
                    up_pending.emplace_back(pos, (uint64_t)va & 0x1fffffff);
                }
            }
            /* w[0] (d)mfc0 k0, rd; w[1] lui k1, hi; w[2] (d)srl(32) k0, k0, sa; w[3] (d)addu k1,
             * k1, k0; the load of the stack pointer within the next 4 */
            if ((w[0] & 0xffdf07ff) != 0x401a0000 || (w[1] & 0xffff0000) != 0x3c1b0000 ||
                (w[3] != 0x037ad821 && w[3] != 0x037ad82d)) {
                continue;
            }
            uint32_t sh = w[2];
            unsigned sa;
            if ((sh & 0xffffffc0) == ((0x001ad000 | ((sh >> 6) & 31) << 6) & 0xffffffc0) &&
                ((sh & 0x3f) == 0x02 || (sh & 0x3f) == 0x3a || (sh & 0x3f) == 0x3e)) {
                sa = ((sh >> 6) & 31) + ((sh & 0x3f) == 0x3e ? 32 : 0);
            } else {
                continue;
            }
            for (unsigned k = 4; k < 8; k++) {
                uint32_t op = w[k] >> 26, base = (w[k] >> 21) & 31, rt = (w[k] >> 16) & 31;
                if ((op == 0x23 || op == 0x37) && base == 27) {
                    /* get_saved_sp loads sp or k1; the same indexing loads irq_stack[cpu] into
                     * another register, uniprocessor kernels included */
                    if (rt == 29 || rt == 27) {
                        int64_t va = (int32_t)((w[1] & 0xffff) << 16) + (int16_t)(w[k] & 0xffff);
                        seen[{(uint64_t)va & 0x1fffffff, (w[0] >> 11) & 31, sa}]++;
                    }
                    break;
                }
            }
        }
    }
    for (auto &kv : seen) {
        if (kv.second > n) {
            n = kv.second;
            best = { std::get<0>(kv.first), std::get<1>(kv.first), std::get<2>(kv.first), 0 };
        }
    }
    uint32_t tmask = 0;
    unsigned nm = 0;
    for (auto &kv : masks) {
        if (kv.second > nm) {
            nm = kv.second;
            tmask = kv.first;
        }
    }
    /* no SMP entry sequence at all: a uniprocessor kernel's single kernelsp, from the entries
     * that set $28 with the kernel's mask */
    for (auto &kv : up_seen) {
        if (seen.empty() && kv.first.second == tmask && kv.second > n) {
            n = kv.second;
            best = { kv.first.first, 0, 0, 0 };
        }
    }
    best.tmask = tmask;
    return best;
}

/* The scan's result. The first call scans. A scan that found nothing (the kernel's text was not
 * in memory yet, say) is repeated on the 1st, 2nd, 4th, 8th, ... later call, so a caller that asks
 * early pays for a few scans, not one per query. */
static const MipsKsp &mips_ksp_get(void)
{
    if (mips_ksp_state.load(std::memory_order_acquire) != 2 ||
        !mips_ksp_found.load(std::memory_order_acquire)) {
        std::lock_guard<std::mutex> g(mips_ksp_lock);
        bool scan = mips_ksp_state.load(std::memory_order_relaxed) != 2;
        if (!scan && !mips_ksp_found.load(std::memory_order_relaxed) &&
            ++mips_ksp_misses >= mips_ksp_next_scan) {
            mips_ksp_misses = 0;
            mips_ksp_next_scan *= 2;
            scan = true;
        }
        if (scan) {
            mips_ksp = mips_find_kernelsp();
            mips_ksp_found.store(mips_ksp.pa && mips_ksp.tmask, std::memory_order_release);
            mips_ksp_state.store(2, std::memory_order_release);
        }
    }
    return mips_ksp;
}

static uint64_t mips_kernelsp_addr(const MipsKsp &k, CPUState *cpu)
{
    CPUArchState *env = (CPUArchState *)panda_cpu_env(cpu);
    uint64_t r = k.reg == 20 ? (uint64_t)env->CP0_XContext
                 : k.reg == 4 ? (uint64_t)env->CP0_Context : 0;

    return k.pa ? k.pa + (r >> k.shift) : 0;
}

/* WORD: the address of this vCPU's kernelsp[cpu] (the engine's task key word): 0 while kernelsp is
 * not found. */
static uint64_t mips_kernelsp_word(void *opaque, CPUState *cpu, uint64_t base)
{
    return mips_kernelsp_addr(mips_ksp_get(), cpu);
}

/* The running task's thread_info: kernelsp[cpu] (its kernel stack) without the stack's offset.
 * Its first member is the task_struct pointer. 0 while kernelsp or the mask is not found, or
 * before the kernel has set this CPU's entry. */
static uint64_t mips_current_task(void *opaque, CPUState *cpu)
{
    const MipsKsp &k = mips_ksp_get();
    uint8_t b[sizeof(target_ulong)];
    uint64_t pa, v = 0;

    if (!k.pa || !k.tmask || !(pa = mips_kernelsp_addr(k, cpu)) ||
        panda_physical_memory_read(pa, b, sizeof(b)) != 0) {
        return 0;
    }
    for (unsigned i = 0; i < sizeof(b); i++) {
        v |= (uint64_t)b[TARGET_BIG_ENDIAN ? i : sizeof(b) - 1 - i] << (8 * (sizeof(b) - 1 - i));
    }
    return (uint64_t)((target_ulong)v & ~(target_ulong)k.tmask);
}
#endif

/* The task key, per target (docs/design/syscall-pairing.md) */
static const PandaTaskKeyDecl LINUX_TASK_KEY = {
    sizeof(PandaTaskKeyDecl),
#if defined(TARGET_X86_64)
    PANDA_TASK_KEY_WORD, PANDA_TASK_REG_X86_KERNEL_GS_BASE, x86_task_word, nullptr,
#elif defined(TARGET_I386)
    PANDA_TASK_KEY_WORD, PANDA_TASK_REG_X86_TR_BASE, i386_tss_word, nullptr,
#elif defined(TARGET_AARCH64)
    PANDA_TASK_KEY_REG, PANDA_TASK_REG_ARM_SP_EL1, nullptr, nullptr,
#elif defined(TARGET_ARM)
    PANDA_TASK_KEY_REG, PANDA_TASK_REG_ARM_SP_SVC, nullptr, nullptr,       /* SP_svc */
#elif defined(TARGET_RISCV64)
    PANDA_TASK_KEY_REG, PANDA_TASK_REG_RISCV_SSCRATCH, nullptr, nullptr,   /* current */
#elif defined(TARGET_PPC64)
    PANDA_TASK_KEY_WORD, PANDA_TASK_REG_PPC_SPRG1, ppc64_paca_word, nullptr,
#elif defined(TARGET_PPC)
    PANDA_TASK_KEY_REG, PANDA_TASK_REG_PPC_SPRG3, nullptr, nullptr,        /* &current->thread */
#elif defined(TARGET_MIPS)
    PANDA_TASK_KEY_WORD, PANDA_TASK_REG_MIPS_EBASE, mips_kernelsp_word, nullptr,
#else
    PANDA_TASK_KEY_NONE, 0, nullptr, nullptr,
#endif
};

static const PandaTaskLocator LINUX_TASK = {
    sizeof(PandaTaskLocator),
    "linux_task",
    LINUX_TASK_KEY,
#if defined(TARGET_MIPS)
    mips_current_task,
#else
    nullptr,
#endif
    nullptr,
};

bool init_plugin(void *self)
{
    /* All of this is Linux's: any other OS stance (-os), unset included, registers nothing */
    if (panda_os_familyno != OS_LINUX) {
        fprintf(stderr, PANDA_MSG "the OS (-os) is not Linux: no task locator\n");
        return false;
    }
    if (panda_task_locator_register(&LINUX_TASK) != 0) {
        fprintf(stderr, PANDA_MSG "another task locator is registered (%s)\n",
                panda_task_locator_name() ? panda_task_locator_name() : "?");
        return false;
    }
    return true;
}

void uninit_plugin(void *self)
{
    panda_task_locator_unregister(&LINUX_TASK);
}
