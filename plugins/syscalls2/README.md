Plugin: syscalls2
===========

Summary
-------

The `syscalls2` plugin provides callbacks that allow notification whenever system calls occur in the guest, and can provide the parameters for each system call as long as the guest operating system (OS) is one of those supported by `syscalls2`.

This is accomplished by automatically generating a bunch of code based on an initial prototypes file. For full details, have a look at `scripts/syscall_parser.py` and one of the prototypes files, such as `generated-in/linux_x86_prototypes.txt`.

For adding support for a new OS or updating the existing ones, see `MAINTENANCE.md`.

The profile is selected from the guest OS name and the target. The OS name is `Panda(os_version=...)`, or the `os` of an image description passed as `Panda(generic=...)` (images written by `pandare2.mkimage` have one); its format is in `plugins/osi/README.md`. Profiles:

* Linux: x86, x86_64, arm, aarch64, mips, mipsel, mips64, mips64el, ppc, ppc64, riscv32, riscv64, loongarch64.
* Windows (x86 and x86_64 only): `windows-32-xpsp2`, `windows-32-xpsp3`, `windows-32-2000`, `windows-32-7sp[01]`, `windows-64-7sp[01]`. No panda-ng test covers them.
* FreeBSD: x86_64 only. No panda-ng test covers it.

Arguments
---------

* `load-info`: boolean, defaults to `false`. Enables loading of system call information for the selected OS profile. This allows more generic processing of system call events, without having to implement individual hooks.
* `abi`: string. Accepted but not used: on mips64 the ABI (o32, n64 or n32) of each system call is taken from its number (4000-4999, 5000-5999, 6000-6999).
* `task_key`: boolean, defaults to `true`. Linux only: pair returns by task (below), or with `false` by the call key (address space and user stack pointer; for tests; on MIPS it loses fork's return, whose ASID changes).

From Python:

```python
panda.load_plugin("syscalls2", {"load-info": True})
```

How calls are dispatched
------------------------

Each profile's system calls are generated as data (`generated/syscall_table_<os>_<arch>.cpp`): per number, its arguments' kinds (which raw argument word, and 32 bits, 32 bits sign-extended, 64 bits or a pair of 32-bit words), its flags (`panda_noreturn`, `panda_doublereturn`) and its callback name. A call is dispatched with two lookups: its number's entry, and the subscriber list of its name. Its arguments are decoded from the words the engine captured at the entry (never read again from the registers), and each `on_sys_*` callback is called through the invoker of its own type, which passes them as that type's arguments. `on_all_sys_enter` / `on_all_sys_return` get the number and address without any decoding, and a `syscall_ctx_t` is built only for `on_all_sys_enter2` / `on_all_sys_return2`, at each delivery: a return's from the words the engine kept with the call. Nothing is saved at a call's entry for its return, except where the engine's record lacks it: the arguments the engine does not capture (MIPS o32's 5th and 6th, on the user stack) and, for `on_all_sys_return2`, the `asid` of a call whose return may run under another one (a vfork or clone child's first return; on MIPS, PowerPC and LoongArch, whose `asid` is a hardware ASID, every call).

The subscriber lists are kept up to date at each `ppp_add_cb_*` / `ppp_remove_cb_*` (and `registerExecPreCallback`), and with them the engine's wants for the numbers they concern: a number nobody subscribes to is not delivered at all (its want byte, tested in translated code), and its return is wanted only if something wants it. A callback that subscribes to a call's return from that call's entry callback gets that call's return.

How returns are paired
----------------------

**Linux guests (every target).** syscalls2 declares the guest's system-call ABIs to the engine ([docs/design/syscall-pairing.md](../../docs/design/syscall-pairing.md)), whose task key comes from the task locator `linux_task` (loaded first), and the engine recognizes these calls, keeps each one whose return a callback wants (with its `syscall_ctx_t`), and pairs it with its return by task. So concurrent calls of threads of one process each get their own return, a call returning on another vCPU is paired, and no hook is added per call. The enter callbacks run before the trap; the return callbacks once the task is back in user mode at the return address (`pc`), as before.

| Target | ABIs declared | Task key |
|---|---|---|
| x86_64 | `syscall`; a 32-bit task's `int 0x80`, and through the vDSO `sysenter` or `syscall` from compat mode (reported under the i386 profile) | the per-CPU top-of-stack word at an offset from `KERNEL_GS_BASE`, decoded from the entry code at `LSTAR` |
| i386 | `int 0x80`; `sysenter` through the vDSO | the TSS's `sp1` (4.19 and later; `sp0` before), at TR's base |
| aarch64 | AArch64 `svc`; AArch32 `svc` (EABI) | `SP_EL1` |
| arm | `svc` (EABI, ARM and Thumb) | `SP_svc` (r13 of SVC mode) |
| riscv64, riscv32 | `ecall` (riscv32: the generic numbers without the time32 calls; a 64-bit argument in two registers, the low half first) | `sscratch` (`current` while in U-mode) |
| mips, mipsel, mips64, mips64el | `syscall`: o32 (4000-), n64 (5000-), n32 (6000-) by number; errors flagged in `$a3` | `kernelsp[cpu]`, its address, register and shift decoded from the exception entry code (a uniprocessor kernel's single `kernelsp`, without an index, counted only where the same exception entry then sets `$28` with `_THREAD_MASK`) |
| ppc | `sc` (errors flagged in CR0.SO) | `SPRG3` (`&current->thread`) |
| ppc64 | `sc` from 64-bit and from 32-bit tasks, `scv` | the PACA's `kstack`, at an offset from `SPRG1` decoded from the system call entry |
| loongarch64 | `syscall` (the generic numbers, as riscv64) | the per-CPU `kernelsp`, at the per-CPU offset in `KS3`, its address decoded from `handle_syscall` and the exception entries |
- A call the kernel restarts (the task traps again) has no return callback; its new entry gets one.
- An `execve` that succeeds has no return callback.
- A signal handler that runs before a call returns doesn't end it: the call returns when the handler's `rt_sigreturn` brings the task back.
- A vfork or clone child's first return (0) in its caller's address space is delivered as a return of the caller's call, before the caller's own (the tables' "double return" calls, and any `shared_child` call).
- A 32-bit ARM kernel restarts a call that has no handler to run inside the kernel: the call's return is the restarted call's value (on other kernels the task traps again: a new entry).
- MIPS o32 arguments 5 and 6 are on the user stack; the host reads user memory on MIPS only through the TLB, so they read as 0 while their page is not in it (as before).

**Windows and FreeBSD guests (x86 and x86_64).** A hook (the `hooks` plugin) at each call's return address, keyed by the return address and the process's ASID: threads of one process making the same call at the same address share the key.

Dependencies
------------

`hooks` where returns are tracked with hooks (Windows and FreeBSD guests); it loads it itself. `linux_task` on Linux guests (it loads it itself): the task key and, on MIPS, the running task. `syscall_ctx_t.asid` is the engine's `panda_current_task_id`: the task locator's current task where it has one (on MIPS the running task's `thread_info`: linux_task reads the kernel's `kernelsp[cpu]` and `_THREAD_MASK` when a context is built, rather than caching it from every kernel block), else the address space (`panda_current_asid`). syscalls2 does not load `hw_proc_id`: a plugin that uses it loads it itself.

APIs and Callbacks
------------------

### Callbacks
The `syscalls2` plugin defines one callback for each system call in each operating system (far too many to list here). The prototypes for each one are in `generated/syscalls_ext_typedefs_<arch>.h` (`x86`, `x64`, `arm`, `arm64`, `mips`, `mips64`, `mips64n32`, `ppc`, `ppc64`, `riscv32`, `riscv64`, `loongarch64`).

Each callback is named `on_${SYSCALLNAME}_enter` for calls and `on_${SYSCALLNAME}_return` for returns. The parameters are the CPU state pointer, program counter, and then the arguments to the system call.

In addition to the OS-specific system calls, there are six callbacks defined that apply to all OSes:

Name: **on_unknown_sys_enter**

Signature:

```C
typedef void (*on_unknown_sys_enter_t)(CPUState *env, target_ulong pc, target_ulong callno)
```

Description: Called when an unknown system call (i.e., one that does not have a callback already defined for it) is invoked in the guest. The system call number will be available in the `callno` parameter.

Name: **on_unknown_sys_return**

Signature:

```C
typedef void (*on_unknown_sys_return_t)(CPUState *env, target_ulong pc, target_ulong callno)
```

Description: Called when an unknown system call (i.e., one that does not have a callback already defined for it) returns in the guest. The system call number will be available in the `callno` parameter.

Name: **on_all_sys_enter**

Signature:

```C
typedef void (*on_all_sys_enter_t)(CPUState *env, target_ulong pc, target_ulong callno)
```

Description: Called for every system call invoked in the guest. The call number is available in the `callno` parameter. This callback does minimal processing on the side of `syscalls2` plugin.

Name: **on_all_sys_return**

Signature:

```C
typedef void (*on_all_sys_return_t)(CPUState *env, target_ulong pc, target_ulong callno)
```

Description: Called whenever any system call returns in the guest. The call number is available in the `callno` parameter. This callback does minimal processing on the side of `syscalls2` plugin.

Name: **on_all_sys_enter2**

Signature:

```C
typedef void (*on_all_sys_enter2_t)(CPUState *cpu, target_ulong pc, const syscall_info_t *call, const syscall_ctx_t *rp)
```

Description: Called for every system call invoked in the guest. The `call` parameter is used to provide information about the system call. The `rp` parameter is used to provide information about the context of the system call (asid, argument values etc). This means that some additional processing is required on the side of the `syscalls2` plugin. You need to have the `load-info` flag enabled for `syscalls2` to use this variant of the callback.

Name: **on_all_sys_return2**

Signature:

```C
typedef void (*on_all_sys_return2_t)(CPUState *cpu, target_ulong pc, const syscall_info_t *call, const syscall_ctx_t *rp)
```

Description: Called whenever any system call returns in the guest. The `call` parameter is used to provide information about the system call. The `rp` parameter is used to provide information about the context of the system call (asid, argument values etc). This means that some additional processing is required on the side of the `syscalls2` plugin. You need to have the `load-info` flag enabled for `syscalls2` to use this variant of the callback.

Name: **on_all_sys_enter_raw**, **on_all_sys_return_raw**

Signature:

```C
typedef void (*on_all_sys_enter_raw_t)(CPUState *cpu, const PandaSyscallCall *call, int64_t ret, uint32_t flags, const syscall_info_t *info)
typedef void (*on_all_sys_return_raw_t)(CPUState *cpu, const PandaSyscallCall *call, int64_t ret, uint32_t flags, const syscall_info_t *info)
```

Description: The raw tier, for C consumers that log or filter every call: each call as the engine delivers it (`panda/syscall-pair.h`), with no `syscall_ctx_t` built. `call` is the engine's record, valid during the callback: the number, the six argument words captured at the entry (also at the return), the trap's pc and length, the task key, the vCPU and the call's id (the same at its entry and its return). `ret` is the return value (0 at an entry), and `flags` the engine's delivery flags: `PANDA_SYSCALL_RETURN`, `_ERROR`, `_MOVED`, `_CHILD` (a vfork or clone child's first return; the caller's return follows), `_RESTART` (the kernel restarts the call: a new entry follows) and `_ENDED` (a successful `execve`: no return value). Returns flagged `RESTART` or `ENDED` are delivered to the raw tier only; the other callbacks never see them. `info` is the number's `syscall_info_t` with `load-info`, else NULL. The arguments are raw words: a 32-bit ABI's 64-bit arguments are two words, and MIPS o32's 5th to 8th arguments are on the user stack, not in `call`. Linux guests (the engine's pairing) only.

Each dispatch takes the cheapest path for the subscribers of the call: the plain callbacks (`on_sys_*`, `on_all_sys_enter` / `_return`) with decoded arguments, the raw tier, and a `syscall_ctx_t` only when `on_all_sys_enter2` / `_return2` subscribers exist.


### API calls
Finally the plugin provides these API calls:

Name: **get_syscall_retval**

Signature:

```C
target_long get_syscall_retval(CPUState *cpu)
```

Description: Retrieves the return value of a system call, abstracting away architecture-specific details. The call must be made in the appropriate context, so that the return value is still available (e.g. in a `on_all_sys_return` callback).

Name: **get_syscall_info**

Signature:

```C
const syscall_info_t *get_syscall_info(uint32_t callno)
```

Description: Returns a pointer to a `syscall_info_t` struct containing information about the specified system call. Available only when the `load-info` flag of the plugin has been turned on.

Name: **get_syscall_meta**

Signature:

```C
const syscall_meta_t *get_syscall_meta(void)
```

Description: Returns a pointer to a `syscall_meta_t` struct containing meta-information about the system calls of the guest operating system. Available only when the `load-info` flag of the plugin has been turned on.

Name: **syscalls2_current_call**

Signature:

```C
bool syscalls2_current_call(CPUState *cpu, uint64_t *id, uint32_t *flags)
```

Description: Inside an enter or return callback on a guest whose returns the engine pairs (Linux): the call's id, the same at its entry and its return, and the engine's delivery flags (`panda/syscall-pair.h`: `PANDA_SYSCALL_RETURN` at a return, `PANDA_SYSCALL_CHILD` at a child's first return). Returns false elsewhere.

Name: **syscalls2_current_args**

Signature:

```C
bool syscalls2_current_args(CPUState *cpu, int64_t *nr, uint64_t args[6])
```

Description: Where `syscalls2_current_call` answers: the call's number and its six argument registers as they were at its entry, the same at its return. A callback that registers on calls whose argument types differ between profiles (or that doesn't need them typed) reads them here. Returns false elsewhere.

Name: **syscalls2_raw_add**, **syscalls2_raw_remove**

Signature:

```C
typedef uint32_t (*syscalls2_raw_pick_t)(void *opaque, int profile, int64_t nr, const syscall_info_t *info);
int syscalls2_raw_add(on_all_sys_enter_raw_with_context_t fn, void *opaque, syscalls2_raw_pick_t pick);
bool syscalls2_raw_remove(int handle);
```

Description: A raw-tier subscriber for some numbers only. `pick` is called at once, for every number of every ABI the guest's profiles have (`nr` -1 stands for every number beyond the tables' range, and the negative ones), and returns what `fn` gets of it: `SYSCALLS2_RAW_ENTER`, `SYSCALLS2_RAW_RETURN`, both or 0. `fn` then gets the entries and returns asked for, as `on_all_sys_enter_raw_with_context` / `on_all_sys_return_raw_with_context` do (`flags` tells them apart), and the engine traps no other number for it: a consumer that logs a few calls pays for those only. `syscalls2_raw_add` returns a handle (up to 16 at once), or -1 (not a Linux guest on the engine's pairing). `syscalls2_raw_remove` drops it.

Name: **syscalls2_call_profile**

Signature:

```C
int syscalls2_call_profile(const PandaSyscallCall *call)
```

Description: For a raw-tier call: the profile (`ProfileType`) whose numbering its number is in, as `syscall_ctx_t.profile` gives it (on x86_64, the 64-bit or the i386 numbers; on mips64, o32, n32 or n64 by the number's range). -1 outside the engine's pairing.



Example
-------

From Python, `panda.ppp` registers a function on one of these callbacks (and loads `syscalls2` if it isn't loaded). The arguments after `cpu` and `pc` are the system call's. From `tests/guest.py`:

```python
@panda.ppp("syscalls2", "on_sys_openat_enter")
def openat(cpu, pc, dfd, filename, flags, *mode):
    try:
        print(panda.read_str(cpu, filename))
    except ValueError:
        pass    # the name isn't paged in
```

`python/examples/example_syscalls.py` is a complete script.

A C plugin registers with `PPP_REG_CB`:

```C
#include "panda.h"
#include "syscalls2/syscalls_ext_typedefs.h"

static void all_sys_enter(CPUState *cpu, target_ulong pc, target_ulong callno) {
    printf("system call %lu at 0x%lx\n", (unsigned long)callno, (unsigned long)pc);
}

bool init_plugin(void *self) {
    panda_require("syscalls2");
    PPP_REG_CB("syscalls2", on_all_sys_enter, all_sys_enter);
    return true;
}

void uninit_plugin(void *self) { }
```

`proc_start_linux` and `osi_linux` are the shipped plugins that use `syscalls2`.
