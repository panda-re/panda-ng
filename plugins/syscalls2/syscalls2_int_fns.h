#pragma once

// returns information about the syscall with the specified number
const syscall_info_t *get_syscall_info(uint32_t callno);

// returns meta-information about the syscalls of the guest os
const syscall_meta_t *get_syscall_meta(void);

// Inside an enter or return callback, on Linux guests on x86_64 and aarch64 (the engine pairs
// the returns): the call's id, the same at its entry and its return, and the engine's delivery
// flags (panda/syscall-pair.h: PANDA_SYSCALL_RETURN, _CHILD for a vfork or clone child's
// first return). False elsewhere.
bool syscalls2_current_call(CPUState *cpu, uint64_t *id, uint32_t *flags);

// Inside an enter or return callback where syscalls2_current_call answers: the call's number and
// its six argument registers as they were at its entry (the engine's PandaSyscallCall). False
// elsewhere.
bool syscalls2_current_args(CPUState *cpu, int64_t *nr, uint64_t args[6]);

// A filtered raw-tier subscriber: @fn gets on_all_sys_enter_raw / on_all_sys_return_raw's
// deliveries (with @opaque) of the numbers @pick asks for, and the engine delivers no others for
// it. @pick is called now, once per number of every ABI (syscalls2_raw_pick_t). Linux guests on
// the engine's targets. Returns a handle (>= 0), or -1.
int syscalls2_raw_add(on_all_sys_enter_raw_with_context_t fn, void *opaque, syscalls2_raw_pick_t pick);

// Remove syscalls2_raw_add's subscriber @handle. False if there is none.
bool syscalls2_raw_remove(int handle);

// The profile (ProfileType) whose numbering a raw-tier call's number is in, as syscall_ctx_t.profile
// gives it, or -1 outside the engine's pairing.
int syscalls2_call_profile(const struct PandaSyscallCall *call);

// BEGIN_PYPANDA_NEEDS_THIS -- do not delete this comment bc pypanda
// api autogen needs it.  And don't put any compiler directives
// between this and END_PYPANDA_NEEDS_THIS except includes of other
// files in this directory that contain subsections like this one.

// returns the system call return value, hiding arch-specific details
target_long get_syscall_retval(CPUState *cpu);

// END_PYPANDA_NEEDS_THIS -- do not delete this comment!
