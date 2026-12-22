/*!
 * @file syscalls_ext_typedefs.h
 * @brief Definitions of types for syscalls2 callbacks.
 */
#pragma once
#include "../syscalls2_info.h"

// BEGIN_PYPANDA_NEEDS_THIS -- do not delete this comment bc pypanda
// api autogen needs it.  And don't put any compiler directives
// between this and END_PYPANDA_NEEDS_THIS except includes of other
// files in this directory that contain subsections like this one.
/**
 * @brief Length of syscall_ctx_t.args: at least the arguments of any system call
 * on all supported platforms.
 */
#define GLOBAL_MAX_SYSCALL_ARGS {{ctx_args}}

/**
 * @brief Maximum size for a syscall argument across all supported platforms.
 */
#define GLOBAL_MAX_SYSCALL_ARG_SIZE 8 //sizeof(uint64_t)

/**
 * @brief Holds information about an ongoing system calls. This is
 * needed in order to be able to make the system call arguments
 * available to the return callback.
 */
struct syscall_ctx {
    int no;               /**< number */
    target_ptr_t asid;    /**< calling process asid */
    target_ptr_t retaddr; /**< return address */
    uint8_t args[GLOBAL_MAX_SYSCALL_ARGS]
                [GLOBAL_MAX_SYSCALL_ARG_SIZE]; /**< arguments */
    bool double_return;
    int profile;
};
typedef struct syscall_ctx syscall_ctx_t;
// END_PYPANDA_NEEDS_THIS -- do not delete this comment!

/* Functions used to populate syscall_ctx_t structs. */
target_long get_return_val(CPUState *env, int profile);
target_ptr_t mask_retaddr_to_pc(target_ptr_t retaddr, syscall_ctx_t *);
target_ptr_t calc_retaddr(CPUState *env, syscall_ctx_t*, target_ptr_t pc);
uint32_t get_32(CPUState *env, syscall_ctx_t*, uint32_t argnum);
int32_t get_s32(CPUState *env, syscall_ctx_t*, uint32_t argnum);
uint64_t get_64(CPUState *env, syscall_ctx_t*, uint32_t argnum);
int64_t get_s64(CPUState *env, syscall_ctx_t*, uint32_t argnum);
uint32_t get_return_32(CPUState *env, syscall_ctx_t*, uint32_t argnum);
int32_t get_return_s32(CPUState *env, syscall_ctx_t*, uint32_t argnum);
uint64_t get_return_64(CPUState *env, syscall_ctx_t*, uint32_t argnum);
int64_t get_return_s64(CPUState *env, syscall_ctx_t*, uint32_t argnum);
void sysinfo_load_profile(int profile, syscall_info_t **syscall_info, syscall_meta_t **syscall_meta);

{% for arch, syscalls in syscalls_arch.items() -%}
#if {{architectures[arch].get('typedef_guard', architectures[arch].get('qemu_target'))}}
#include "syscalls_ext_typedefs_{{arch}}.h"
#endif
{% endfor %}
// WIP - How can we expose these to pypanda given that they need syscall_ctx which dependes on #DEFINES
// BEGIN_PYPANDA_NEEDS_THIS -- do not delete this comment bc pypanda
// api autogen needs it.  And don't put any compiler directives
// between this and END_PYPANDA_NEEDS_THIS except includes of other
// files in this directory that contain subsections like this one.
PPP_CB_TYPEDEF(void, on_all_sys_enter, CPUState *cpu, target_ulong pc, target_ulong callno);
PPP_CB_TYPEDEF(void, on_all_sys_enter2, CPUState *cpu, target_ulong pc, const syscall_info_t *call, const syscall_ctx_t *ctx);
PPP_CB_TYPEDEF(void, on_all_sys_return, CPUState *cpu, target_ulong pc, target_ulong callno);
PPP_CB_TYPEDEF(void, on_all_sys_return2, CPUState *cpu, target_ulong pc, const syscall_info_t *call, const syscall_ctx_t *ctx);
PPP_CB_TYPEDEF(void, on_unknown_sys_enter, CPUState *cpu, target_ulong pc, target_ulong callno);
PPP_CB_TYPEDEF(void, on_unknown_sys_return, CPUState *cpu, target_ulong pc, target_ulong callno);
// END_PYPANDA_NEEDS_THIS -- do not delete this comment!

/*
 * The raw tier: every call as the engine delivers it (panda/syscall-pair.h), without a
 * syscall_ctx_t. @call is the engine's record (number, the six argument words captured at the
 * entry, pc, task key, vCPU, id), valid during the callback only; @ret the return value (0 at an
 * entry); @flags the engine's delivery flags (PANDA_SYSCALL_RETURN, RESTART, ERROR, MOVED, CHILD,
 * ENDED); @info the number's syscall_info_t with load-info, else NULL. Returns flagged RESTART or
 * ENDED are delivered here, and nowhere else. Linux guests on the engine's targets only.
 */
struct PandaSyscallCall;
PPP_CB_TYPEDEF(void, on_all_sys_enter_raw, CPUState *cpu, const struct PandaSyscallCall *call, int64_t ret, uint32_t flags, const syscall_info_t *info);
PPP_CB_TYPEDEF(void, on_all_sys_return_raw, CPUState *cpu, const struct PandaSyscallCall *call, int64_t ret, uint32_t flags, const syscall_info_t *info);

/*
 * syscalls2_raw_add's @pick: the directions (SYSCALLS2_RAW_ENTER, SYSCALLS2_RAW_RETURN) its
 * subscriber gets of number @nr of profile @profile (a ProfileType), @info that number's
 * syscall_info_t with load-info, else NULL. @nr is -1 for every number syscalls2 does not list
 * apart (beyond its tables' range, negative): those are delivered together, or not at all.
 */
#define SYSCALLS2_RAW_ENTER 1u
#define SYSCALLS2_RAW_RETURN 2u
typedef uint32_t (*syscalls2_raw_pick_t)(void *opaque, int profile, int64_t nr, const syscall_info_t *info);

/* vim: set tabstop=4 softtabstop=4 noexpandtab ft=cpp: */
