/* Linux MIPS: the running task, from the kernel's kernelsp[cpu], read when asked.
 *
 * Shared by syscalls2 (its task key and syscall_ctx_t.asid) and osi_linux (the current task).
 * It needs no kernelinfo: the array is found by scanning the kernel's exception entry code.
 * Nothing runs per block; the scan runs once, at the first query.
 *
 * Everything here has internal linkage: include it from one source file per plugin.
 */
#pragma once

#if defined(TARGET_MIPS)

#include <atomic>
#include <cstdint>
#include <cstring>
#include <map>
#include <mutex>
#include <tuple>
#include <vector>

#include "panda.h"

/*
 * Linux MIPS's task key: kernelsp[cpu], the running task's kernel stack top, which every exception
 * entry loads (get_saved_sp): "(d)mfc0 k0, Context or XContext; lui k1, %hi(kernelsp); (d)srl k0,
 * k0, n; (d)addu k1, k1, k0; lw/ld sp, %lo(kernelsp)(k1)". The array's address, the register and
 * the shift are read from that sequence in the kernel's text (scanned once, at physical 0-64 MiB);
 * the CPU's index is that register shifted. kernelsp is in KSEG0/CKSEG0. (A uniprocessor kernel
 * loads it without the index: not decoded, the call key is used.)
 */
struct MipsKsp {
    uint64_t pa;                            /* kernelsp's physical address; 0: not found */
    unsigned reg, shift;                    /* CP0 4 (Context) or 20 (XContext), >> shift */
    uint32_t tmask;                         /* _THREAD_MASK (THREAD_SIZE - 1); 0: not found */
};
static std::atomic<int> mips_ksp_state{0};  /* 0 not scanned, 2 scanned */
static std::atomic<bool> mips_ksp_found{false}; /* the last scan found kernelsp and the mask */
static MipsKsp mips_ksp;
static std::mutex mips_ksp_lock;
static uint64_t mips_ksp_misses, mips_ksp_next_scan = 1;

static MipsKsp mips_find_kernelsp(void)
{
    std::vector<uint8_t> buf(1 << 16);
    std::map<std::tuple<uint64_t, unsigned, unsigned>, unsigned> seen;
    std::map<uint32_t, unsigned> masks;
    uint32_t w[8] = {};
    MipsKsp best = {};
    unsigned n = 0;

    for (uint64_t pa = 0; pa < (64ull << 20); pa += buf.size()) {
        if (panda_physical_memory_read(pa, buf.data(), buf.size()) != 0) {
            break;
        }
        for (size_t i = 0; i < buf.size(); i += 4) {
            const uint8_t *b = &buf[i];
            memmove(w, w + 1, 7 * sizeof(w[0]));
            w[7] = TARGET_BIG_ENDIAN ? (uint32_t)b[3] | b[2] << 8 | b[1] << 16 | (uint32_t)b[0] << 24
                                     : (uint32_t)b[0] | b[1] << 8 | b[2] << 16 | (uint32_t)b[3] << 24;
            /* every exception entry (SAVE_SOME) points $28 at the task's thread_info, at the
             * base of its kernel stack: "ori $28, sp, _THREAD_MASK; xori $28, _THREAD_MASK" */
            if ((w[6] & 0xffff0000) == 0x37bc0000 && (w[7] & 0xffff0000) == 0x3b9c0000 &&
                (w[6] & 0xffff) == (w[7] & 0xffff) && ((w[6] + 1) & w[6] & 0xffff) == 0) {
                masks[w[6] & 0xffff]++;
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
                uint32_t op = w[k] >> 26, base = (w[k] >> 21) & 31;
                if ((op == 0x23 || op == 0x37) && base == 27) {
                    int64_t va = (int32_t)((w[1] & 0xffff) << 16) + (int16_t)(w[k] & 0xffff);
                    seen[{(uint64_t)va & 0x1fffffff, (w[0] >> 11) & 31, sa}]++;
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
    n = 0;
    for (auto &kv : masks) {
        if (kv.second > n) {
            n = kv.second;
            best.tmask = kv.first;
        }
    }
    return best;
}

/* The scan's result. The first call scans. With retry, a scan that found nothing (the kernel's
 * text was not in memory yet, say) is repeated, on the 1st, 2nd, 4th, 8th, ... later call that
 * asks for a retry, so a caller that asks early pays for a few scans, not one per query. A
 * caller that retries must not share its copy with one that doesn't. */
static const MipsKsp &mips_ksp_get(bool retry = false)
{
    if (mips_ksp_state.load(std::memory_order_acquire) != 2 ||
        (retry && !mips_ksp_found.load(std::memory_order_acquire))) {
        std::lock_guard<std::mutex> g(mips_ksp_lock);
        bool scan = mips_ksp_state.load(std::memory_order_relaxed) != 2;
        if (!scan && retry && !mips_ksp_found.load(std::memory_order_relaxed) &&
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
    uint64_t r = k.reg == 20 ? (uint64_t)env->CP0_XContext : (uint64_t)env->CP0_Context;

    return k.pa ? k.pa + (r >> k.shift) : 0;
}

/* The address of this vCPU's kernelsp[cpu] (the engine's task key word): 0 while kernelsp is
 * not found. */
[[maybe_unused]] static uint64_t mips_kernelsp_word(void *opaque, CPUState *cpu, uint64_t base)
{
    return mips_kernelsp_addr(mips_ksp_get(), cpu);
}

/* The running task's thread_info: kernelsp[cpu] (its kernel stack) without the stack's offset.
 * Its first member is the task_struct pointer. 0 while kernelsp or the mask is not found (a
 * uniprocessor kernel's kernelsp has no index), or before the kernel has set this CPU's entry. */
static target_ulong mips_task_id(CPUState *cpu, bool retry = false)
{
    const MipsKsp &k = mips_ksp_get(retry);
    uint8_t b[sizeof(target_ulong)];
    uint64_t pa, v = 0;

    if (!k.pa || !k.tmask || !(pa = mips_kernelsp_addr(k, cpu)) ||
        panda_physical_memory_read(pa, b, sizeof(b)) != 0) {
        return 0;
    }
    for (unsigned i = 0; i < sizeof(b); i++) {
        v |= (uint64_t)b[TARGET_BIG_ENDIAN ? i : sizeof(b) - 1 - i] << (8 * (sizeof(b) - 1 - i));
    }
    return (target_ulong)v & ~(target_ulong)k.tmask;
}

#endif /* TARGET_MIPS */
