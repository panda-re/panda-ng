# Tests

Each test is a script run with pandare2's Python; its docstring says what it checks and how to
run it. `tests/run` runs them by area, tier and arch from the metadata each declares (below,
"Running tests"). Build that Python once:

```sh
nix build .#python -o result-python      # python3 with pandare2: the engine, the plugins
export PANDA_PYTHON=$PWD/result-python/bin/python3
```

| kind | tests | needs |
|---|---|---|
| static | `static/refs.py [arch...]` | nothing, no guest: every engine and plugin function, C type and CPUArchState field pandare2 names exists, on every arch (`nix build .#checks.x86_64-linux.pandare2-refs`) |
| static | `static/layout.py <engine>/include/panda-ng [arch...]` | nothing, no guest: pandare2's cffi lays out CPUState, CPUArchState and the engine's structs as gcc does, on every arch (`nix build .#checks.x86_64-linux.layout`) |
| static | `static/capabilities.py`, `static/capability_policy.py`, `static/capability_admission.py`, `static/startup_capabilities.py <patched tree>` | Python (and a C compiler for the native policy), no engine/guest: the startup capabilities (`record`, `taint`; none by default), their parsing and seal, admission without them, and where the record capability acts in the patched tree |
| static | `static/replay_conflicts.py` | Python and a C compiler, no engine or guest: the replay table (what replay refuses, takes from the log or allows), replay start and the record check (`nix build .#checks.x86_64-linux.replay-conflicts`) |
| static | `static/vanilla_inventory.py` | Python only: every patch digest/classification and overlay covered; not a vanilla parity test |
| static | `static/proc_status.py` | a C compiler, no engine or guest: the process status records' decision, cut out of `panda_proc.c`, against a table of provider states (no provider, unusable, pending, each refusal, strict after startup, names re-read), every `panda_why` has a name, and no dispatch path calls a status function (`nix build .#checks.x86_64-linux.proc-status`) |
| static | `static/events_registry.py` | Python, C compiler and GLib, no engine or guest: the event registry (`events.c`) against a model under ASan/UBSan: binding, pending, mismatch, refusal, dispatch order, instance data, unload, RCU, UUIDv5 vectors (`nix build .#checks.x86_64-linux.events-registry`) |
| static | `static/hooks_events.py` | Python, C and C++ compilers and GLib, no engine or guest: the hooks plugin (`hooks.cpp`) on a fake engine with the real registry under ASan/UBSan: `hooks.hit` declaration, signature and UUID, a subscriber's struct, asid/mode filters and order, add/remove/duplicate/disable bookkeeping, grace-period frees, unload (`nix build .#checks.x86_64-linux.hooks-events`) |
| static | `static/lifecycle.py` | Python, C compiler and GLib, no engine or guest: transient cancellation/reset-hook lifetime and fast-restore notification (`nix build .#checks.x86_64-linux.lifecycle`) |
| static | `static/replay_bh.py <patched replay/replay-events.c>` | Python and a C compiler, no engine or guest: pending BH coalescing and reentrant event drains (`nix build .#checks.x86_64-linux.replay-bh`) |
| static | `static/replay_native.py` | Python and a C compiler, no engine or guest: extracted native mutation guards (`nix build .#checks.x86_64-linux.replay-native`) |
| static | `static/guest_layout.py <engine>/include/panda/guest-layout` | Python, no guest: the guest-write layout map the engine build generated from its debug info agrees with the committed bindings (`bindings_layout.py`) on every arch (`nix build .#checks.x86_64-linux.guest-layout`) |
| static | `static/guest_view.py` | Python with cffi, no engine or guest: pandare2's env view turns field assignments into the engine's env writes, through pointers by path (`nix build .#checks.x86_64-linux.guest-view`) |
| static | `static/replay_policy.py` | Python only, no engine or guest: RR admission and observe-only wrapper policy (`nix build .#checks.x86_64-linux.replay-policy`) |
| static | `bash static/syscalls_dispatch.sh <output binary>` | a C++ compiler, no engine or guest: generated syscalls2 dispatch and PPP subscriptions (`nix build .#checks.x86_64-linux.syscalls2-dispatch`) |
| static | `bash static/syscalls2_dump.sh <output file> [<target>...]` | a C and a C++ compiler, no engine or guest: every row of syscalls2's generated tables and `syscall_info_t` arrays as text, per target; diff two versions' outputs to see what a change to the generator or its inputs changes. Fails if a row's table and info disagree |
| static | `osi_isf_check.py <plugin dir> [--manifest corpus.json] [--out matrix.json]` | osi_isf's host tool `osi_isf_check`, no guest: synthetic ISFs laid out as Linux 2.6.24 to 6.13 on x86_64, i386, arm, aarch64, mips and riscv get each capability's strategy for their era and arch; damaged ones (a member removed, the wrong width or type for the version, a kernel-lift member unverified or reference-carried, a symbol only in a System.map) lose exactly the capabilities that read it, and `allow_untrusted` brings back those that only lacked trust. With a manifest of real ISFs (each optionally with the kernel's DWARF ISF as truth), no capability the report claims reads an input the truth disagrees with |
| smoke | `smoke.py <arch>` | nothing: boots the firmware, loads C plugins (CI runs it on every PR) |
| smoke | `vnc.py` | nothing: on x86_64's firmware, a run with no display option listens on no port (pandare2 passes `-display none`), and `-vnc` with `password-secret=` starts and asks for VNC authentication (CI runs it on every PR) |
| fast restore after a cold boot | `fastrestore_cold.py <arch> [restores]` | nothing: the firmware, booted cold (no loadvm before), takes a fast snapshot and restores it several times; each restore loads, verifies and runs on (x86_64, aarch64, riscv64) |
| guest suite | `guest api osi_isf blocks block_activation block_toggle callbacks calls mem mmio late reset teardown asidstory tbpc hookalias hooks_rr rr rrcb rrstop rrload rr_tsc fuzz fastrestore fastcov syscalls taint taint_mmio taint_errors` | an image (below); `run.sh` runs them |
| every arch | `busybox.sh [arch...]` | nix and network: builds `mkbusybox.py` images (a linux_builder kernel, a busybox initramfs, an ext2 disk) for 12 arches and runs `taint taint_mmio taint_errors` on them through `run.sh`, about 3 minutes. CI runs it on PRs that touch taint or record/replay, and nightly |
| more guest tests | `physmem rr_blocks fastrestore_guards fastrestore_hotplug fastrestore_vsock` | an image; not in `run.sh`'s default list (x86_64-only, or need extra host tools: see each docstring) |
| test machines | `testmachine.py <busybox json> [--smp N] [--intel]` | a `mkbusybox.py` image (x86_64, aarch64, armel, riscv32, riscv64, mipsel, mipseb, mips64el, mips64eb, powerpc, powerpc64, powerpc64le, loongarch64, i386; `busybox.sh i386` fetches i386's Debian 12 kernel, modules, ISF and busybox): builds and checks its test machine (below) |
| every variant | `run_variants.py <images> --tests "..."` | `mkbusybox.py` images: each test with every variant its `PANDA_TEST` declares for the image's arch (`--smp 4`, `--intel`, `--thumb`), images in parallel, xfail items listed, not run. Nightly CI runs `inject inject_helpers inject_hold inject_pagein inject_rr` this way on `busybox.sh`'s images |
| fast restore and translated code | `fastrestore_code.py <busybox json> [--smp N]` | a `mkbusybox.py` image (x86_64 or aarch64), on its test machine: after a fast restore (dirty-page and full paths), code patched in place since the snapshot (self-modifying, and a binary overwritten in place) runs as the snapshot had it, and the rest of the translated code stays cached (no TB flush) |
| the embedding API | `embed_api.py <busybox json> [workdir]` | a `mkbusybox.py` image (x86_64 or aarch64), whose kernel boots `programs/embed.c` as /init; no pandare2 `Panda`: the engine library dlopened through cffi and run as an embedding host runs it (`qemu_init`, `qemu_main_loop`). Hypercall registration and answers, memory reads and writes and a register read from the callback, the round trip (gated at 500 us), a snapshot save and load that restores memory, `panda_qmp_emit_event` reaching a QMP client (a bad payload dropped, each thread's events in order), the end of the run. CI runs it in the busybox-guest step |
| pandare2 for embedders | `embed_panda.py <busybox json> [workdir]` | the same image and guest as `embed_api.py`, on `Panda(host_args=[...])`: `@panda.hypercall` under TCG and, on an x86_64 or aarch64 host with `/dev/kvm`, KVM (else that case prints SKIP); from the callback, the embedding API through `panda.libpanda`: registers, a snapshot save and load, QMP events and commands, an MMIO region; the engine's single hypercall callback, and arguments given after the constructor. CI runs it in the busybox-guest step |
| TB flush on two vCPUs | `flush_smp.py <busybox image>` | a `mkbusybox.py` image (x86_64, aarch64 or riscv64), booted afresh with two vCPUs: a flush requested from one vCPU while another's is pending still comes before the requester runs more guest code |
| process identifier under KPTI | `kpti.py <busybox json> [--intel]` | a `mkbusybox.py` image (x86_64) and the kernel's ISF (linux_builder's `cosi.x86_64.json.xz` beside the kernel, or `--isf`): its test machine (booted with `nokaslr`, for the ISF), as GenuineIntel (`--intel`: page-table isolation on) or AMD (off, the control); `current_asid` is OSI's for one process in user and kernel mode, and `asid_changed` doesn't fire for PTI's CR3 switches |
| OSI against /proc | `osi_isf_proc.py <busybox json> [--isf ISF] [--provenance P] [--allow-untrusted] [--nokaslr] [--drop TYPE.MEMBER] [--expect CAP=STATUS,...]` | a `mkbusybox.py` image, whose kernel can be any (`mkbusybox.py --kernel`), and its ISF (linux_builder's `cosi.<arch>.json.xz` beside the kernel, or `--isf`, e.g. a kernel-lift ISF): its test machine, booted with KASLR if the kernel has it; each capability osi_isf reports available agrees with the guest's `/proc` (process list, names, parents, start times, a process's mappings and paths across a mount, modules, the current process in kernel and user mode), and each it reports unavailable answers "not available" |
| OSI facts and lifecycle against /proc | `osi_isf_facts.py <busybox json> [--isf ISF] [--provenance P] [--allow-untrusted] [--drop TYPE.MEMBER] [--expect CAP=STATUS,...] [--out results.json]` | as `osi_isf_proc.py`, with `lifecycle=true`: a process of `programs/osifacts.c` (threads, a file at an offset, a pipe, TCP, UDP and unix sockets, ids set apart) has the facts its `/proc/<pid>` and `/proc/net` show (threads and mm, argv and environment in its address space, exe, cwd, root, ids, capability sets, fds with paths, flags, offsets, sockets and pipes, mappings with permissions, offsets and inodes); the lifecycle events of a CLONE_PARENT child, threads that exit alone and together, a CLONE_VFORK child that execs, exits by code and by signal, an orphan and a pid-recycling loop agree with what the shell saw; a capability reported unavailable says so. Its last lines are a `CAP` line per capability |
| process filters | `proc_filter.py <busybox json> [--smp N] [--startup unbound\|autoload]` | a `mkbusybox.py` image whose kernel osi_isf can follow (all 13; `--smp 1`, the default, on MIPS without an MT SMP kernel) and its ISF beside the kernel: its test machine; filters by name (and a name over 15 characters), prefix, the agent's pid, and a pid and an exact process added while that program runs; copies of fastcov run under those names, directly and through an exec, with a shell loop on the other vCPU. At every user-mode block the vCPU's mask is exactly the filters osi's current process satisfies (so also at the first instruction after an exec), `proc_filter_changed` runs only for changes, the pid filter follows a recycled pid (pid_max lowered) and the exact-process filter does not; a filter added without a provider is kept, pending, and matches once osi_isf loads; `--startup unbound`: a filter still without a provider at startup fails it, with the report naming the filter and what pandare2 lacked to load osi_isf; `--startup autoload`: pandare2 loads osi and osi_isf at startup by itself |
| callbacks by process | `cb_proc_filter.py <busybox json> [--smp N] [--runs R]` | as `proc_filter.py`: two copies of fastcov under two names, filtered by name, and a Python `before_block_exec` per filter (`proc_filter=`), with a shell loop on the other vCPU: each callback runs, only on a vCPU whose mask has its filter, and the workload finishes on 2 vCPUs; an unsupported callback type refuses a filter; a removed filter is cleared from its callback |
| process filters in record/replay | `proc_filter_rr.py <busybox json> [workdir] [--runs R]` | busybox x86_64, aarch64 (osi_isf; the machine snapshot is copied into the work directory, which holds the recordings): a callback filtered by name, hooks filtered by two filter ids and by `procname=`, and `proc_filter_changed`, recorded and replayed: the replay sees the same calls in the same order at the same pcs; a recording made without osi_isf or filters, replayed twice with them (and a pid filter added at a program start in the replay): both replays agree, each filtered hook hits exactly its filters' processes |
| hooks by process | `hooks_proc.py <busybox json> [--smp N] [--runs R]` | as `proc_filter.py` (x86_64, aarch64, riscv64, loongarch64, the four MIPS images, powerpc; `--smp 1` on MIPS without an MT SMP kernel; not run on i386): one program run through two links (two names), hooked at its entry in user mode: a `procname=` hook fires only in one name's processes, a hook by a pid filter's id only in that process, unfiltered hooks in both; a filtered hook added before the provider waits for it and then fires like one added after |
| hook teardown | `hook_teardown.py <busybox json> [--smp N] --end stop\|end\|unload` | x86_64, aarch64: `procname=` hooks, alone and sharing a filter with other hooks and callbacks, deleted, with their filter removed while live, and left live to the end of the run (`stop_run`, `end_analysis`, or `unload_plugin("hooks")` first): no error in any order, and every filter made for `procname=` is removed |
| procname= and pid= callbacks | `procname_cb.py <busybox json> [--smp N] [--runs R] [--keep-pid]` | as `proc_filter.py`: a before_block_exec with `procname=` (registered before the run) and one with `pid=` the agent's pid (registered while it runs, deleted before the programs run), while copies of fastcov run under the name, directly and through an exec, and under another name with a shell loop (on the other vCPU with `--smp 2`). In user mode each runs only in its own process (osi), in kernel mode only while its vCPU's mask has its filter; each program's first user block is its entry point; callbacks with the same procname share a filter, removed with the last of them; a type the engine can't filter raises ValueError; without a provider the callbacks register, their filters pending; `procname=` with `proc_filter=` runs where either matches, and setting `proc_filter` releases the procname filter; `--keep-pid` keeps the pid callback through the runs |
| process status records | `proc_status.py <busybox json> [--smp N] [--broken mismatch]` | as `proc_filter.py`: a `procname=` callback and a filter added before any provider are pending (`no_provider`), as is the provider record; a type that cannot carry a filter raises ValueError with `type_unfilterable`; with osi_isf loaded and the kernel not yet run, pending (`provider_pairing`, from osi_isf); once the guest runs, active, and the callback runs; `disable()` gives disabled; a mask whose filter was removed is unavailable (`filter_removed`); `proc_status()` lists the provider, the filters and the filtered callback; `--broken mismatch`: an ISF from another build makes them unavailable (`isf_mismatch`, the reason from osi_isf) and the callback never runs |
| osi_linux's current process | `osi_linux_busybox.py <busybox json>` | a test machine's image (x86_64, aarch64, mipsel, mipseb and mips64el; on mips64eb osi_linux asserts reading a task's group leader) with its kernel's `osi.<arch>.config` beside the kernel: at each getpid and getppid return of 50 shells, osi_linux's current process has the guest's pid and ppid; on MIPS (current task from the task locator, `kernelsp[cpu]`) hw_proc_id is not loaded |
| task locator | `task_locator.py <busybox json> [--os linux\|windows\|unset]` | as `osi_linux_busybox.py`: with syscalls2 and osi_linux, linux_task is the one locator; on MIPS `panda_task_current` is the thread_info of osi_linux's current task at each getpid return, `Panda.get_id` equals it, and the kernel's text is scanned once (elsewhere `get_id` is the ASID); after linux_task unloads there is no locator and syscalls2 still reports each return; with `--os windows` (x86_64) or `unset` linux_task refuses to load and registers nothing, and `get_id` is the ASID; with `windows` syscalls2 refuses to load too, and `Panda.load_plugin` raises `ValueError` for it |
| engine address hooks | `hookeng.py <busybox json> [--smp N]` | a `mkbusybox.py` image (x86_64, aarch64, armel, riscv64, loongarch64, the four MIPS images, powerpc, powerpc64), or an i386 one: its test machine (4 vCPUs where it boots them); hooks added from a callback later in the same block, at its chained successor and on a page that had none (when each first fires, none missed after; 4 vCPUs too), inserts and removes from host threads and callbacks while every vCPU runs the code (no call after a removal returned), thousands of transient hooks over 700 processes (dead sites reclaimed, page bits cleared), a hook inside an instruction (warned about, never called), a MIPS delay slot, a Thumb address with and without its Thumb bit, and refusal under KVM (by the engine, the hooks plugin and pandare2; `tests/programs/hookeng.c`, `tests/hookeng_c.c`) |
| hooks plugin | `hooks.py <busybox json> [--smp N]` | a `mkbusybox.py` image (x86_64, aarch64): its test machine; Python hooks of every type, C hooks, asid and kernel/user filters, hooks in kernel code, several hooks at one address and on adjacent instructions, hooks added late, removed and disabled, the same code at two virtual addresses, a block crossing a page, the plugin path, unload, and C hooks replaced on 4 vCPUs at once (`tests/programs/hooks_<arch>.S`, `tests/hooks_c.c`; record/replay is `hooks_rr.py` in the guest suite) |
| kernel function arguments | `kernel_func_arg.py <busybox json>` | a `mkbusybox.py` image (any of the arches above, or i386): its test machine; `panda_kernel_func_arg_loc` is each architecture's kernel calling convention, and a hook at `do_fchownat` reads the arguments `chown` and `chown -h` pass (registers, and the stack on i386 and arm) through the engine and pandare2's `linux_kernel` convention; `set_arg` there changes the group the kernel sets |
| lazy translation callback | `tbtrans.py <busybox json> [--smp N]` | a `mkbusybox.py` image (x86_64, aarch64): its test machine; nothing registered keeps every vCPU off QEMU's plugin translation path, and a block, instruction or memory callback or coverage, registered before the start or in the middle of a run, switches every vCPU to it and sees the code that was already translated; a hook does not switch it |
| user memory from kernel code under domain "no access" | `arm_dacr_read.py <busybox json> [--count N]` | a `mkbusybox.py` image (arm, aarch64): its test machine; at each `vfs_write` of a marker (a kernel hook) the user buffer is read through the debug path and the user-access path, with ARM's user domain "no access" in DACR (as kernels built with CONFIG_CPU_SW_DOMAIN_PAN leave it, or set by the test; nothing to set under LPAE), and a debug write reaches the file |
| short-descriptor walks and DACR, bare metal | `arm_dacr_bare.py` | nothing: on the virt board's Cortex-A15, tables built from a callback; for the ARMv6 and ARMv5 walks, a domain that is "no access" or reserved still lets debug reads and writes through, the CPU's own access still faults, and the user-access read opens the domain and leaves DACR as it was |
| user memory from kernel code with SUM clear | `riscv_sum_read.py <busybox json> [--count N]` | a `mkbusybox.py` image (riscv64, riscv32): its test machine; at each `write` of a marker the user buffer is read at the system-call entry (syscalls2) and at the kernel's `vfs_write` (a kernel hook, S-mode with sstatus.SUM clear) through `cpu_memory_rw_debug`, `qemu_plugin_read_memory_vaddr`, `panda.virtual_memory_read` and `guest.read_virt_user`, and a debug write at `vfs_write` reaches the file |
| RISC-V debug walks and SUM, bare metal | `riscv_sum_bare.py [--arch riscv64\|riscv32]` | nothing: the virt board without firmware, Sv39 or Sv32 tables built from a callback; in S-mode (and VS-mode on riscv64) with SUM clear and set, debug reads and writes reach a user page and a supervisor page, the CPU's own access to the user page is refused only with SUM clear; in U-mode a debug read reaches the user page only |
| helper fills reach memory callbacks | `zeroing.py <busybox json>` | a `mkbusybox.py` image (aarch64): its test machine; a DC ZVA between two hypercalls is reported to the virtual and physical before/after-write callbacks as aligned stores of 0 that cover exactly the block DCZID_EL0 names, before events seeing the old bytes; the rest of the buffer is untouched |
| MIPS GIC compare at unmask | `gic_vp_mask_mips.py [--arch mipsel\|mips]` | nothing: the configurable machine with a mips-gic and a bare-metal program (`programs/gicmask_mips.S`, `build_gicmask.sh`); a local compare that expired while masked raises its CPU pin as soon as VP_SMASK unmasks it, VP_RMASK lowers it, and VP_COMPARE_MAP moves it to the new pin (before the fix it came one 32-bit counter wrap later, about 43 s) |
| syscalls2 on every vCPU | `syscalls_smp.py <busybox json> [--smp N]` | a `mkbusybox.py` image (x86_64, aarch64): its test machine with N vCPUs (4 is the case; 1 the control), a `dd bs=1` pinned to each vCPU with on_all_sys_enter/return subscribed: no crash, and every read and write entered and returned |
| system calls against the kernel | `syscall_truth.py <busybox json> [--smp N] [--intel]` | a test machine's image (any of the arches above): its test machine runs workloads (on mips64 also o32 and n32 programs, on ppc64 a program calling through scv and, big-endian, 32-bit programs; loongarch64: one gap, as syscalls2 does not load there) (pipelines, fork/exec, tasks blocked and moved between vCPUs, threads, signals, return paths incl. restarts, vfork and clone3; on aarch64 also as 32-bit tasks; on x86_64 and i386 a 32-bit program through int 0x80 and the vDSO) under the guest's ftrace: syscalls2 (its returns paired by the engine) reports each call the kernel records, with its arguments, on its vCPU, in order, and each call's return is the kernel's. `SC2_ARGS=task_key=false`: the call key (skipped on MIPS, where it cannot pair a fork); `SC2_SETS_LOG=0`: one pending set, so that calls are evicted and none is mispaired |
| system calls that leave a call pending | `syscall_races.py <busybox json> [--smp N] [--intel]` | as `syscall_truth.py` (its checks, with `--set races`): tasks killed while blocked and their kernel stacks reused, a read whose signal handler longjmps out 10000 times, execve of missing paths under a 1 kHz timer, tasks killed while blocked in a CLONE_VFORK clone, and the return callback removed and added again every 20 ms under load; no return is delivered twice or for a call the kernel ended earlier, no failed execve is reported ENDED, child returns are still delivered after the kills, and the engine's pending calls go back to where they were |
| pending sets under pressure | `syscall_pressure.py <busybox json> [--smp N] [--threads N]` | a test machine's image (x86_64, aarch64, riscv64): 3,000 threads blocked in FUTEX_WAIT, then one FUTEX_WAKE, with syscalls2 subscribed to every entry and return; against the guest's ftrace, each blocked call gets exactly one return and the returned values are the kernel's |
| eviction takes the oldest call | `syscall_evict_age.py <busybox json> [--smp N] [--rounds R]` | a test machine with 2 or more vCPUs (x86_64, aarch64, riscv64): one pending set (`PANDA_SYSCALL_PAIR_SETS_LOG=0`) and skewed vCPU load; a call evicted before its return is the oldest in the set, whichever vCPU entered it |
| syscalls2 unloaded under load | `syscall_unload.py <busybox json> [--smp N] [--cycles C]` | a test machine (x86_64, aarch64, riscv64; 4 vCPUs): syscalls2 loaded and unloaded 100 times while every vCPU makes calls; no crash, nothing delivered or pending after an unload, and a new load pairs again |
| system calls into SQLite | `syscalls_logger.py <busybox json> [--payload none\|strings\|buffers] [--flush]` | a `mkbusybox.py` image (x86_64, aarch64; osi_isf names the processes when the kernel's ISF is beside it): a small workload (cat, dd, stat of a missing path) logged by syscalls_logger; its calls are in the database with names and argument types, each return paired with its entry, noreturn calls and ended execves flagged, open's path and execve's argv as string payloads, a read's buffer capped at 64 bytes, and penguin's `syscall` and `event` views give ENOENT, the path and the process name; the errno table has the guest's numbers; `--flush` finishes the database with `syscalls_logger_flush()` after `run()` instead of unloading |
| syscalls2 under record/replay | `syscall_rr.py <busybox json> [workdir]` | a test machine (x86_64, aarch64, riscv64): syscalls2's calls (ids, flags, numbers, arguments, returns) are the same in a recording and two replays; a register write from a syscalls2 callback while recording is refused, through the API and as a raw write |
| a skipped call is not an entry | `syscall_skip.py <busybox json> [--count N]` | a test machine (x86_64, aarch64, arm): a plugin syscall-event consumer skips getpid next to syscalls2; syscalls2 reports no entry for a skipped call and the engine keeps nothing pending for it |
| system calls syscalls2 misses | `syscall_gaps.py <busybox json>` | a test machine (x86_64, aarch64, arm, mipsel on an M14Kc): guest programs between ftrace and syscalls2: Thumb SVC in IT blocks, OABI swi (gap: misnumbered), microMIPS SYSCALL (gap: not reported), the vsyscall page and the vDSO (gaps: not reported and not disclosed); with a clocksource the vDSO does not read, each date's clock_gettime is reported |
| in-process debugger | `pydbg.py <busybox json> [--smp N] [--no-gdb]` | a `mkbusybox.py` image (x86_64, aarch64): its test machine; `panda.dbg` breakpoints with a Python condition stop before the hooked instruction (its hooks run once), registers, memory and capstone disassembly at the stop, single steps, the same breakpoint stopping ten times in a row, `stop()` from a hook, from a system call's entry (at the kernel's entry point) and return, and from a memory callback, `interrupt()` from another thread, in a `step(n)` and right after `cont()`, the gdb-style shorthand (`b`, `c`, `si`, `x/`, `info r`, `p`, `d`), and gdb attached with `-gdb` seeing the same stop; `--smp 4`: the vCPU that hit is reported, no vCPU runs while stopped, a step moves only one vCPU |
| in-process debugger, context view | `pydbg_context.py <busybox json> [--smp N] [--isf ISF] [--sample FILE]` | a `mkbusybox.py` image (x86_64, aarch64): its test machine; stop kinds and breakpoint ids, listeners' events, the vCPU list, register groups (the flags as the gdbstub reports them), instructions around the pc; the view's sections, changed registers, colour, width and `$NO_COLOR`, memory that can't be read, the process only once osi_isf is loaded; `repl()` showing each stop once |
| in-process debugger, step over and out | `pydbg_over.py <busybox json> [--smp N] [--intel]` | a `mkbusybox.py` image (x86_64, aarch64): its test machine and `programs/stepover_<arch>.S`, two processes with the same code and stack addresses; `next()` over calls, system calls, faults, a rep and tail calls stays in one process at one stack depth, `finish()` out of a recursion, of tail calls and of a kernel function; a breakpoint, `interrupt()` and the timeout end both; both follow threads that move from vCPU to vCPU, and not a vfork's child; a step that the VM stops before its instruction is taken again; steps that arrive at breakpoints hit them once, also at an instruction that faults and at a rep, and other hooks there run as often as without a debugger. `--intel`: a kernel with KPTI |
| in-process debugger, DAP | `pydbg_dap.py <busybox json> [--smp N]` | a `mkbusybox.py` image (x86_64, aarch64): its test machine, `dapclient.py` and `programs/stepover_<arch>.S`; `serve_dap()`: framing and what is not DAP, addresses and the socket's mode, breakpoints with conditions, registers, memory, disassembly, the console, stepping and pause, stops from scripts, leaving in each way, at the client's own stops and at a script's, and attaching again, a second client, a client that stops reading, the machine's end |
| in-process debugger, symbols | `pydbg_symbols.py <busybox json> [--smp N] [--isf ISF] [--gdb GDB]` | a `mkbusybox.py` image (x86_64, aarch64) and its kernel's ISF: its test machine and `programs/frames.c`, a PIE and a shared library without frame pointers; nothing is loaded before the first question; backtraces from the kernel into the program, from guest memory alone and with the host's files, at each instruction of a function, at a system call's entry and in an interrupt, the kernel's part against `/proc/self/stack`; functions without unwind information; a file of another build is refused; breakpoints by name and line; `list`; DAP's stackTrace, scopes and setBreakpoints. `--gdb`: gdb-multiarch's backtrace at the same stop |
| in-process debugger, ELF and DWARF | `static/dbg_symbols.py` | nothing: the symbol, unwind and line table readers on `programs/frames.c`'s files, and on damaged ones |
| in-process debugger, Arm and Thumb | `pydbg_thumb.py [arm\|aarch64]` | nothing (bare metal, 32-bit Cortex-A15): each step of a loop of Arm and Thumb code disassembles as the program has it, in the vCPU's mode; `next()` over a call from Arm to Thumb, `finish()` out of it |
| in-process debugger, KVM | `pydbg_kvm.py <busybox json>` | a `mkbusybox.py` image (x86_64), booted under KVM (needs `/dev/kvm`): `breakpoint()` refuses, `interrupt()` stops the VM with the registers KVM holds, the context view, memory reads, a single step and `cont()` work, `next()` and `finish()` refuse; `serve_dap()` states no breakpoints, and pause, registers and stepping work |
| syscalls2 under KVM | `syscalls_kvm.py <busybox json>` | the x86_64 test machine's kernel booted under KVM: syscalls2 refuses, warns or reports the calls (gap: it loads and reports none) |
| system-call pairing is pay for use | `syscall_pair_tcg.py <busybox json> [--declared]` | a test machine's image (any arch above): with `-d op`, no translated block calls the engine's pairing without a declaration; with syscalls2 loaded, the trap and return-to-user sites do |
| syscalls2's raw tier | `syscalls2_raw.py <busybox json>` | a `mkbusybox.py` image (x86_64, aarch64): sc2_probe subscribes on_all_sys_enter2 / return2 with on_all_sys_return_raw alongside; a successful execve's end reaches the raw tier flagged ENDED (and not return2), a stopped and continued sleep is restarted (RESTART), the raw call is syscalls2_current_call's, and each return2 context (built at the return) equals its entry's |
| reset/restore lifecycle | `lifecycle.py <image>` | real public owner reset-hook ordering, ordinary/fast restore notifications, rejection, unregister/re-register and hardware reset; pending/held/injected slot and safe teardown cases are host-only in `static/lifecycle.py` |
| replay safety | `replay_guard.py <image> [workdir]` | record/replay observer and mutation refusal |
| recorded RAM effects | `replay_effect.py <x86_64 image> [workdir]` | deferred overlapping RAM writes, then two fresh producer-free replays |
| hypercalls, KVM and TCG | `hypercall_accel.py <busybox json> [--accel tcg\|kvm] [--bench]` | a `mkbusybox.py` image, whose kernel boots `programs/hcall.c` as /init; on x86_64 under TCG and under KVM (that part skips without `/dev/kvm`), on the other arches under TCG: a `@panda.hypercall` handler's arguments, guest memory and registers, `observe_only`, `after_guest_hypercall`, `disable_hypercall`, an embedding-API consumer next to the handlers, an exception in a handler, and (x86_64, aarch64) two vCPUs calling at once while handlers come and go. `--bench` times a call |
| hypercall observers | `hypercall_observe.py <x86_64, aarch64 or riscv64 image> [workdir]` | hypercalls answered by an embedding-API consumer and a `@panda.hypercall` handler: `after_guest_hypercall` (number, arguments, answerer, answer, logged writes) and observe-only `guest_hypercall` see every one live, recording and in a replay with only observers, which matches the recording at the same instruction counts |
| guest writes | `hypercall_rr.py <x86_64, aarch64 or riscv64 image> [workdir]` | a `mutates=True` hypercall handler's memory and return-register writes (through the guest-write API) recorded, then replayed without the handler, with it registered (it must not run) and again |
| malformed RAM effects | `replay_effect_invalid.py <x86_64 image> <recording prefix> [workdir]` | copies a passing `replay_effect.py` log; rejects unknown version, oversized length and truncated payload; retains original recording |
| benchmark | `bench_cb.py <image>` | an image, and `PANDA_PLUGIN_DIR` from `nix build .#test-plugins` (the `tests/plugins/cbcount` C baseline): ns per callback in C, bare cffi and `@panda.cb_*` |
| constructor | `construct.py [case...]` | nothing, no guest: the argv each `Panda(...)` form builds, which keyword wins over an image, and the errors (`nix build .#checks.x86_64-linux.pandare2-construct`) |
| several Pandas | `multi.py [case...]`, `multi.py guests <x86_64 json> <aarch64 json>` | nothing (the guests case: two images): Pandas in one process, each case in a child process (`nix build .#checks.x86_64-linux.pandare2-multi`) |
| bare metal | `blocks_bare.py mips\|ppc`, `timer_loadvm.py` (aarch64 loadvm with the timer's interrupt pending), `machine.py <arch>...`, `machine_sw.py <arch>...`, `machine_builder.py` | nothing |
| boards | `board.py <at91sam9260.so>`, `machine_raw.sh <engine bin> [arch...]`, `engine/tests/modules/` | see "Boards" |

## Images

The guest tests take an image description written by `pandare2.mkimage`: a distribution's cloud
image with a `root` snapshot at a logged-in serial shell, plus the guest kernel's symbols (Volatility
ISF and osi_linux kernelinfo). Build them with the PANDA that will run them: the snapshot is taken
by that PANDA, with the arguments pandare2 restores it with.

```sh
$PANDA_PYTHON -m pandare2.mkimage debian-13-x86_64 debian-13-aarch64 debian-13-riscv64 \
    ubuntu-24.04-x86_64 ubuntu-24.04-aarch64 -o ~/panda-images
```

Each writes `<name>.qcow2`, `<name>.json`, `<name>.isf.json.xz` and `<name>.kernelinfo.conf`.
Downloads (cloud images, kernel debug packages) are cached in `~/.cache/panda-images`; once a
kernel's vmlinux is extracted there, its debug package (1-1.8 GB) can be deleted. Building is one
boot under TCG plus symbol extraction: on a 2026 x86_64 server, all five in parallel, 5-6 min
each for debian-13, 11 min for ubuntu x86_64 and 21 min for ubuntu aarch64, downloads included.
`debian-13-ppc64` is also a recipe; the suite isn't run on it yet.

## Test machines

`testmachine.py` turns a `mkbusybox.py` image into a machine for tests that run guest programs:
the image's kernel and machine arguments with an initramfs of the image's busybox and the guest
agent (`programs/agent.c`) as `/init`, snapshotted at the agent's first poll (one boot, 3-6 s) and
cached next to the image (`machines/`, or `$TESTMACHINE_CACHE`). A test copies the snapshot,
reverts to it (0.3-0.6 s) and moves files and commands through the agent's hypercalls and guest
memory (`Agent.put`, `run`, `get`): no boot and no serial console. The agent mounts `/dev`,
`/proc`, `/sys`, tracefs and `/tmp`.

Machines exist for x86_64, i386, aarch64, arm (busybox-armel), riscv64, the four MIPS images and the
three PowerPC ones. Several vCPUs need more on two of them (`smp_args` in `testmachine.py`):
- 32-bit MIPS (malta): the other CPUs are MT VPEs of a 34Kf. The kernel needs
  `CONFIG_MIPS_MT_SMP` (a release 2 kernel) and enough `CONFIG_NR_CPUS`, read from its embedded
  config. linux_builder's mipsel/mipseb kernels are release 1, so with `smp` > 1 the machine boots
  the SMP variant beside the image's kernel (`vmlinux.mipsel_smp`, its ISF
  `cosi.mipsel_smp.json.xz`) when there is one. linux_builder doesn't ship those: the flake's
  `kernels-mips-smp` (`nix/kernels-mips-smp`) builds them from its source, and `busybox.sh` copies
  them into its download directory. QEMU's Coherent Processing System (P5600, I6400) puts every CPU in one core, which a
  kernel boots only through MT or R6 VPs. The VPEs run round-robin (`thread=single`): QEMU's MT
  model halts and wakes them across vCPU threads, which loses wake-ups. Without such a kernel, and always on mips64, the machine
  boots one CPU and the `smp` variant skips it.
- PowerPC e500 kernels sync the timebase with a spin handshake between two CPUs. Under
  round-robin TCG each step waits for a vCPU switch (100 ms), so bringing up a CPU takes many
  minutes; the machine runs its vCPUs in threads (`-accel tcg,thread=multi`).

On MIPS and 32-bit PowerPC the host
reaches user memory only through the guest's software-filled TLB, so the agent there uses a
64 KiB buffer and touches it before each hypercall; on big-endian guests the host packs its
requests in the guest's byte order. An arch needs:

1. **An image**: `mkbusybox.py <arch>` (all 13 of its arches have one; i386's kernel is Debian 12's,
   which loads its disk and file system modules from the initramfs).
2. **The system layer** in `programs/sys.h`, under the compiler's arch macro: `NR_<name>` for the
   calls the agent makes, `sc(n, a, b, c, d, e, f)` (a system call returning `-errno` on error),
   `hc(op, a, b, c)` (penguin's hypercall instruction with the magic in the number register and in
   argument 0, op, a, b and c in arguments 1-4, the host's answer in the return register; the
   instructions the engine decodes are in engine patches 0003-0008), `hc_setup()`,
   `clone_fn(flags, stack, ctid, fn)`, `SIGRETURN_ASM` and `_start`.
3. **The build**: the arch in `programs/build.sh`'s list for `agent` (its nixpkgs `pkgsCross`
   name and flags), then `sh tests/programs/build.sh agent`.
4. **The machine**: its pandare2 arch in `testmachine.AGENT_ARCH`.

## Running tests

`tests/run` collects one item per test, arch and variant from each test file's `PANDA_TEST`
metadata, selects them and runs each in its own process, through pytest (`tests/pandatest/`):

```sh
tests/run --tier static                     # the static tier, in parallel
tests/run smoke --arch x86_64
tests/run taint --arch x86_64,aarch64       # the taint tests on busybox guests
tests/run testmachine --build-fixtures      # builds the missing machines first
tests/run --list --explain taint            # what would run, why, the commands, what is skipped
```

Terms are areas (`taint`), test names (`smoke`, `static/refs`) or item id globs
(`'testmachine[x86_64,*smp=4*]'`: `*` and `?` match, brackets are literal); none selects
everything. `--tier` and `--arch` take comma-separated lists. `--variants default` runs each
variant at its default value only; `--variants all` (the default) runs every combination. Other
options go to pytest (`-x`, `-k`).

Arches are named by the engine target they run on (`libpanda-<target>-softmmu.so`), in item ids,
metadata and `--arch`; `--arch` also takes `mkbusybox.py`'s names:

| arch | mkbusybox | | arch | mkbusybox |
|---|---|---|---|---|
| `x86_64` | `x86_64` | | `ppc` | `powerpc` |
| `aarch64` | `aarch64` | | `ppc64` | `powerpc64` |
| `arm` | `armel` | | `ppc64le` | `powerpc64le` (on the `ppc64` target) |
| `mips` | `mipseb` | | `riscv64` | `riscv64` |
| `mipsel` | `mipsel` | | `loongarch64` | `loongarch64` |
| `mips64` | `mips64eb` | | `i386`, `riscv32` | none |
| `mips64el` | `mips64el` | | | |

**The engine** is a `tools/dev/dev.sh` build: `--build <dir>` (default `<repo>/.dev`, or
`$PANDA_DEV_DIR`). `PANDA_PYTHON`, `PANDA_LIB`, `PANDA_PLUGIN_DIR`, `PANDA_ENGINE_SRC` (the patched
QEMU tree) and `PANDA_ENGINE_PREFIX` (its installed headers) override it, e.g. for a
`nix build .#python` result. pytest runs from `$PANDATEST_PYTHON`, else `$PANDA_PYTHON` or the
build's Python if it has pytest (the dev shell's Python, and so `.dev/bin/python3`, has it), else
`python3` on `PATH`; the tests themselves run with the
engine's Python. An item whose engine, plugin, host tool or fixture is missing is skipped, with
the reason.

**Running.** Static and harness items run at once (`--jobs`, default 8). Guest items run one at
a time, each after a resource guard: at least 45 GB free on `/home` (`PANDATEST_MIN_FREE_GB`),
8 GB `MemAvailable` (`PANDATEST_MIN_MEM_GB`), no build holding the build directory's lock or
`$PANDATEST_BUILD_LOCK`, and no `ninja` or `meson` process. While the guard fails, the item waits,
re-checking every 30 s, for up to `$PANDATEST_GUARD_WAIT` seconds (default 1800); if it still
fails, the item is skipped with the reason, never passed (`--no-wait`: skipped at once). Every item runs pinned with `taskset -c` to `--cpus`
(default `$PANDATEST_CPUS`, or `64-79` on a host with at least 80 CPUs) and under `timeout`. Each
gets a work directory and a private `TMPDIR`; busybox and cloud images are copied into it, as
`run.sh` does.

**Results** go to `--out` (default `$TMPDIR/panda-tests-<time>`): `junit.xml`, `results.json`
(per item: its id, outcome, reason, duration, log, the fixture's name and identity, the item's
hash, and the engine build's git revision and whether its tree had uncommitted changes),
`logs/<item>.log`, and the work directories of the items that failed (`--keep`: all of them).

**Expected failures** (`xfail`) run, and report XFAIL while they fail; an entry that passes
reports XPASS, which fails the run, so stale entries come out.

### Metadata

A test file declares a literal dict (read with `ast`: collecting imports nothing):

```python
PANDA_TEST = dict(
    area="syscalls",                    # what it covers: selected by name
    tier="guest",                       # static | harness | guest | stress | bench
    arches=["x86_64", "aarch64"],       # one item per arch (none: one item)
    fixture="testmachine",              # none | busybox | testmachine[-smpN] | cloud-<distro>
    plugins=["syscalls"],               # checked in the plugin directory ("test:<name>": built by the test)
    variants=dict(smp=[1, 4], intel=[False, True]),   # one item per combination (--variants all)
    xfail=[dict(when=dict(arch="aarch64", smp=4), reason="...", issue="#NN")],
    always=False,                       # run on every change
    args=["{fixture}"],                 # the argv after the script (this is the default with a fixture)
    env={"SCTRACE_OBSERVER": "syscalls"},
    needs=["cc", "glib"],               # cc, c++, glib, pandare2, all-targets, py:<module>, a program
    timeout=1800,                       # seconds (default: 1800 guest, 900 static and harness)
    nix_check="layout",                 # the flake check that runs this file
    covers=["x86_64", "aarch64"],       # without arches: the arches its one item runs guests on
)
```

`args` and `env` may name `{fixture}` (the image json the test takes), `{arch}`, `{panda_arch}`,
`{work}` (the item's work directory), `{repo}`, `{engine_src}`, `{engine_prefix}` and
`{plugin_dir}`. A shell script puts the dict in a comment (`# PANDA_TEST = dict(...`), and a
module that is not a test says `PANDA_TEST = None`. Files without metadata are listed as "no
metadata: not run by tests/run".

The variants are `smp` (`--smp N`, and the machine `testmachine-<arch>-smpN`), `intel` (x86_64
only: `--intel`, `testmachine-<arch>-intel`), `form` (`SCOBSERVE_LEAN`: `call`, `lean`, `entry`)
and `backend` (`PANDA_SYSCALLS_BACKEND`); `pandatest/meta.py` defines them, each with its default
value (`smp` 1, `intel` False, `form` `call`, `backend` `trap`, the syscalls plugin's own default).
A test can give a variant as `dict(values=[...], default=..., arches=[...], extra={arch: [...]})`:
its own default, the only arches it applies to, and more values on some arches.
An item's id is its test, arch and variants: `testmachine[x86_64,intel=1,smp=4]`.

`tools/docs/gen.py` derives where each feature in `docs/features.toml` is tested from this
metadata: the arches (or `covers`) of the tests the feature lists, split into the ones a workflow
runs the test on (CI) and the rest (by hand). A test a feature lists must have metadata.
`tools/docs/ci_evidence.py --run <id>` checks the nightly part against a guest-suite run's results.

`static/flake_checks.py` (the flake check `flake-checks`) checks that every flake check that runs
a test script is the `nix_check` that script's metadata names, and the other way round.

### Fixtures

| name | what | where |
|---|---|---|
| `busybox-<arch>` | a `mkbusybox.py` image | `$PANDATEST_BUSYBOX`, else `<cache>/busybox/<recipe>/`: `busybox-<mkbusybox arch>.json` |
| `testmachine-<arch>[-smpN][-intel]` | a test machine on `busybox-<arch>` | `$TESTMACHINE_CACHE`, else `<cache>/machines` |
| `cloud-<distro>-<arch>` | a `pandare2.mkimage` image | `$PANDATEST_IMAGES`, else `<cache>/images/<distro>-<arch>.json` |

`<cache>` is `$PANDATEST_CACHE`, else `~/.cache/panda-tests`. A missing fixture skips its items
unless `--build-fixtures` is given; then it is built before the first guest item that needs it
(a busybox image needs `tests/busybox.sh`'s downloads, in `$PANDA_BUSYBOX_DL` or
`~/.cache/panda-busybox`). Each fixture has an identity: for an image, a hash of its json and the
size and modification time of the files it names; for a machine, its directory's name, whose key
hashes everything it is built from.

## Running the suite with run.sh

```sh
tests/run.sh ~/panda-images                      # every image in the directory, the default tests
TESTS="rr rrcb" tests/run.sh ~/panda-images/debian-13-x86_64.json
```

`run.sh` runs the images in parallel (`JOBS`) and the tests on each image one after another, each
on its own copy of the image, so the shared images are never written. Results go to
`$OUT/results`, one line per run, with each run's log in `$OUT/<image>/<test>.log`; a failing run
keeps its image copy and work dir (`KEEP=1` keeps all of them). `TIMEOUT` (default 1800 s) bounds
each test. On non-x86_64 images it sets `RRCB_NO_ICOUNT=1`: rrcb then checks the callbacks without
comparing the guest's icount reads, which are not exact there yet.

The full default run (19 tests on 5 images, all at once) took 19 minutes on that server.

## Performance tools

These tools are independent of the guest suite runner. Offline protocol selftests need only
stdlib Python and Linux `taskset` (util-linux); no engine or guest fixture is needed:

```sh
python3 -I tests/perf/test_perf.py
nix build .#checks.x86_64-linux.perf-tools
```

The independent `perf-tools` flake check uses pinned Python, Bash, coreutils, util-linux and a
C compiler. It runs the protocol selftests, shell syntax checks and the real `idlework.c` CPU
workload once on the host for correctness, including invalid repetition-count rejection.
This does not boot an engine or establish guest correctness or performance.

`tests/perf/run.py` documents its schema-1 configuration and artifact requirements. `--check`
validates configuration offline; `--execute CONFIG.json NEW_OUT` is only for an explicitly
reserved quiet window, with already prepared inputs and no concurrent builds. It compares the
installed shared-engine launcher with matching vanilla QEMU and identical shared A/A aliases,
rotates sample order, preserves every repeat and requires correctness/exit markers before
samples. No icount or writable guest drives are allowed. Artifacts/configuration/logs are
hashed, and shared-engine mappings must actually be observed in `/proc`. Reanalyze retained
evidence with `python3 -I tests/perf/analyze.py NEW_OUT`; contamination invalidates a campaign.
There is no automatic performance verdict or mandatory shared-host timing threshold.

`tests/perf/op_costs.py <images>/busybox-<arch>.json` (x86_64, aarch64) measures what one of each
operation costs: hypercalls, registers, memory, OSI, callbacks, snapshots, injected system calls and
the debugger's stops; `--full` adds record/replay and idle plugins. It uses the CPU time of the
thread that does the work and prints medians with quartiles, so it is usable on a busy host for finding
slow operations and for before/after numbers. It passes no verdict either.

`perf/idlework.c` checks sort ordering/permutation, its VM against a scalar reference and a CRC
known vector. `perf/mkinitrd.sh STATIC_BUSYBOX STATIC_IDLEWORK NEW_OUT.gz` packages separately
prepared, static target-compatible inputs using cpio and gzip; it refuses existing output.
Keep exact compiler/configuration records. The minimal read-only initrd accepts `pt=iw-cpu:N`.
Host correctness alone is not integrated boot evidence.

`bench_cb.py` is callback attribution, not an end-to-end acceptance gate. It needs pandare2,
`qemu-img`, a standalone snapshot-bearing qcow2 JSON fixture and the C baseline plugin above.
It privately copies the fixture, retains all positive-count repeats and summarizes medians
rather than the fastest repeat. Bound the whole process externally; serial commands are
bounded individually. Missing C phases are explicitly skipped, not a pass. Restore/activation
is outside dispatch samples. `engine/scripts/offcost-gate.sh` is retained only as a historical
series-vs-series diagnostic: it does not measure the shipped shared engine or establish
vanilla parity.

## Boards

- `machine.py`, `machine_sw.py`: the engine's built-in `configurable` machine from
  `pandare2.MachineBuilder`; no image or external board needed.
- `machine_raw.sh <dir with qemu-system-*> [arch...]`: the same machine without PANDA, on the
  launcher (`nix build .#qemu`, then `result/bin`).
- `board.py <at91sam9260.so>`: an external board loaded with `-M path:name`. The board comes from
  rehosting/qemu_builder's at91sam9260-board branch, built against the engine's SDK
  (`nix build .#plugin-sdk`, then its `panda-board-cc`, or the flake's `lib.<system>.mkBoard`).
- `engine/tests/modules/run.sh <dir with qemu-system-aarch64> <sdk>` and `configurable.sh`: panda
  modules, the SDK's ABI checks and the configurable machine on an aarch64 engine. They assemble
  aarch64 guest code with `as`/`ld`, so run them on an aarch64 host or with aarch64 binutils
  first on `PATH`. `nix build .#board-example` builds `ext-devices.c` as a module.
