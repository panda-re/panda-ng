#pragma once
typedef struct CPUState CPUState;
typedef struct syscall_ctx syscall_ctx_t;
struct sc2_table;

/*
 * SYSCALLS2_ENGINE: Linux guests on the targets below. The engine recognizes the calls of the ABIs
 * syscalls2 declares (panda/syscall-pair.h), keeps each one whose return a callback wants, and
 * pairs it with its return (by task, exactly). syscalls2 tells it which numbers' entries and
 * returns its subscribers want.
 */
#if defined(TARGET_I386) || defined(TARGET_ARM) || defined(TARGET_RISCV) || \
    defined(TARGET_MIPS) || defined(TARGET_PPC) || defined(TARGET_LOONGARCH64)
#define SYSCALLS2_ENGINE 1
#else
#define SYSCALLS2_ENGINE 0
#endif

#if SYSCALLS2_ENGINE
struct PandaSyscallCall;
/* Per vCPU, while syscalls2 delivers one of the engine's calls on it (not thread_local: in a
 * plugin each access to one calls __tls_get_addr) */
typedef struct syscalls2_vcpu {
    const struct PandaSyscallCall *call;    /* the call being delivered */
    union {
        struct {
            uint32_t flags;                 /* the delivery's */
            uint32_t changed;               /* a subscription changed during the delivery */
        };
        uint64_t flags_changed;
    };
    uint64_t a[6];                          /* the arguments, for the call's own callbacks */
} __attribute__((aligned(64))) syscalls2_vcpu_t;
#define SYSCALLS2_VCPUS 256
extern syscalls2_vcpu_t syscalls2_vcpus[SYSCALLS2_VCPUS];
#define SYSCALLS2_VCPU(cpu) (&syscalls2_vcpus[(cpu)->cpu_index & (SYSCALLS2_VCPUS - 1)])
#endif

/* syscall_ctx_t.profile and syscalls2_call_profile(). The values do not change: syscalls_logger
 * stores them in its databases. 7 to 11 and 13 were the Windows and FreeBSD profiles, and stay
 * reserved. */
enum ProfileType {
    PROFILE_LINUX_X86,
    PROFILE_LINUX_X86_INT80,
    PROFILE_LINUX_ARM,
    PROFILE_LINUX_AARCH64,
    PROFILE_LINUX_MIPS32,
    PROFILE_LINUX_MIPS64N32,
    PROFILE_LINUX_MIPS64,
    PROFILE_LINUX_X64 = 12,
    PROFILE_LINUX_RISCV64 = 14,
    PROFILE_LINUX_PPC,
    PROFILE_LINUX_PPC64,
    PROFILE_LINUX_LOONGARCH64,
    PROFILE_LINUX_RISCV32,
    PROFILE_LAST
};

// table:  the profile's system calls (sc2_tables.h, generated/syscall_table_*.cpp)
// get_return_val:  function to get the return value for this system call
// calc_retaddr:  function to fetch the address this system call returns to
// get_32, get_s32, get_64 and get_s64:  used at syscall_enter to get the
//   requested argument to the system call as the given type (the API of the same names)
// get_return_32, get_return_s32, get_return_64, get_return_s64:  not really
//   sure, but maybe like the above 4 but to be called during syscall_return???
struct Profile {
    const sc2_table *table;
    target_long  (*get_return_val )(CPUState *);
    target_ulong (*calc_retaddr )(CPUState *, target_ulong);
    uint32_t     (*get_32 )(CPUState *, syscall_ctx_t*, uint32_t);
    int32_t      (*get_s32)(CPUState *, syscall_ctx_t*,  uint32_t);
    uint64_t     (*get_64)(CPUState *, syscall_ctx_t*, uint32_t);
    int64_t      (*get_s64)(CPUState *, syscall_ctx_t*, uint32_t);
    uint32_t     (*get_return_32 )(CPUState *, syscall_ctx_t*, uint32_t);
    int32_t      (*get_return_s32)(CPUState *, syscall_ctx_t*, uint32_t);
    uint64_t     (*get_return_64)(CPUState *, syscall_ctx_t*, uint32_t);
    int64_t      (*get_return_s64)(CPUState *, syscall_ctx_t*,uint32_t);
    void *syscall_info;
    void *syscall_meta;
};

/* Each profile's table (generated/syscall_table_<os>_<arch>.cpp) */
extern const sc2_table sc2_table_linux_arm64, sc2_table_linux_riscv64,
    sc2_table_linux_arm, sc2_table_linux_mips, sc2_table_linux_mips64, sc2_table_linux_mips64n32,
    sc2_table_linux_x64, sc2_table_linux_x86, sc2_table_linux_ppc, sc2_table_linux_ppc64,
    sc2_table_linux_loongarch64, sc2_table_linux_riscv32;
