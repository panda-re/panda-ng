/*
 * The few QEMU definitions that the engine functions extracted by tests/static/unit/extract.py
 * use, for host-only unit tests. The atomics have the semantics of QEMU's include/qemu/atomic.h
 * (qatomic_read/set relaxed, cmpxchg and inc/dec sequentially consistent, acquire loads and
 * release stores), written with the same compiler builtins, so ThreadSanitizer sees the same
 * memory orders the engine is built with.
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */
#ifndef UNIT_COMPAT_H
#define UNIT_COMPAT_H

#include <assert.h>
#include <errno.h>
#include <inttypes.h>
#include <pthread.h>
#include <sched.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define qatomic_read(p)             __atomic_load_n(p, __ATOMIC_RELAXED)
#define qatomic_set(p, v)           __atomic_store_n(p, v, __ATOMIC_RELAXED)
#define qatomic_load_acquire(p)     __atomic_load_n(p, __ATOMIC_ACQUIRE)
#define qatomic_store_release(p, v) __atomic_store_n(p, v, __ATOMIC_RELEASE)
#define qatomic_rcu_read(p)         __atomic_load_n(p, __ATOMIC_ACQUIRE)
#define qatomic_rcu_set(p, v)       __atomic_store_n(p, v, __ATOMIC_RELEASE)
#ifndef UNIT_CMPXCHG_HOOK
#define UNIT_CMPXCHG_HOOK(p) ((void)0)
#endif
#define qatomic_cmpxchg(p, o, n) ({                                                    \
    __typeof__(*(p)) _o = (o);                                                         \
    UNIT_CMPXCHG_HOOK(p);                                                              \
    (void)__atomic_compare_exchange_n(p, &_o, n, false, __ATOMIC_SEQ_CST,              \
                                      __ATOMIC_SEQ_CST);                               \
    _o; })
#ifndef UNIT_INC_HOOK
#define UNIT_INC_HOOK(p) ((void)0)
#endif
#define qatomic_inc(p)       ((void)(UNIT_INC_HOOK(p), __atomic_fetch_add(p, 1, __ATOMIC_SEQ_CST)))
#define qatomic_dec(p)       ((void)__atomic_fetch_sub(p, 1, __ATOMIC_SEQ_CST))
#define qatomic_fetch_dec(p) __atomic_fetch_sub(p, 1, __ATOMIC_SEQ_CST)

#define likely(x)   __builtin_expect(!!(x), 1)
#define unlikely(x) __builtin_expect(!!(x), 0)
#define QEMU_ALIGNED(n) __attribute__((aligned(n)))
#define QEMU_ALWAYS_INLINE __attribute__((always_inline))
#define QEMU_BUILD_BUG_ON(x) _Static_assert(!(x), #x)
#define G_GNUC_INTERNAL
#define ROUND_UP(n, d) (((n) + (d) - 1) & -(0 ? (n) : (d)))
#define container_of(ptr, type, member) ((type *)((char *)(ptr) - offsetof(type, member)))

static inline void cpu_relax(void)
{
#if defined(__x86_64__) || defined(__i386__)
    __builtin_ia32_pause();
#elif defined(__aarch64__)
    __asm__ volatile("yield");
#endif
}

typedef pthread_mutex_t QemuMutex;
#define qemu_mutex_init(m)   pthread_mutex_init(m, NULL)
#define qemu_mutex_lock(m)   pthread_mutex_lock(m)
#define qemu_mutex_unlock(m) pthread_mutex_unlock(m)
static inline void unit_unlockp(QemuMutex **m) { qemu_mutex_unlock(*m); }
#define UNIT_CAT2(a, b) a##b
#define UNIT_CAT(a, b) UNIT_CAT2(a, b)
#define QEMU_LOCK_GUARD(m)                                                            \
    QemuMutex *UNIT_CAT(unit_guard_, __LINE__) __attribute__((cleanup(unit_unlockp))) = \
        (qemu_mutex_lock(m), (m))

typedef struct CPUState {
    int cpu_index;
} CPUState;

#endif
