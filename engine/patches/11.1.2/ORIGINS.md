# Where each patch comes from, and its license

<!-- REUSE-IgnoreStart -->
Every patch in this series carries two trailers before its `---`:

- `SPDX-License-Identifier:` the licenses of the QEMU 11.1.2 files the patch changes (from
  each file's header; a file without one is GPL-2.0-or-later under QEMU's `LICENSE`, and an
  LGPL "version 2 or later" header is read as LGPL-2.1-or-later). A change to a file is under
  that file's license. `REUSE.toml` at the top of the repository repeats these.
<!-- REUSE-IgnoreEnd -->
- `Origin:` where the change was first written:
  - `upstream qemu <commit>`: a backport (none in this series);
  - `panda-re/panda`: ported from classic PANDA (none in this series; classic PANDA's code is
    in `engine/src/`, not in patches);
  - `panda-re/qemu`: from panda-re/qemu, panda-ng's earlier QEMU fork (the `pandang` series);
  - `penguin`: from rehosting/qemu_builder, penguin's QEMU series;
  - `new`: written for panda-ng.

The trailers are part of each commit message in an `import-series.sh` tree, so
`export-series.sh` keeps them. Add both to a new patch, and update this table when the series
changes (the export does not rewrite this file). "Uncertain" in a note marks a judgement call.

Counts: new 90, penguin 25, panda-re/qemu 6.

| # | subject | origin | license | note |
|---|---|---|---|---|
| 0001 | system: the embedding API's core callbacks and build wiring | penguin | GPL-2.0-or-later AND MIT | qemu_builder main (penguin's series) |
| 0002 | build: emit shared libraries for the embedding API | penguin | GPL-2.0-or-later | qemu_builder main (penguin's series) |
| 0003 | target/mips: route guest hypercalls to the embedding API | penguin | GPL-2.0-or-later AND LGPL-2.1-or-later | qemu_builder main (penguin's series) |
| 0004 | target/arm: route guest hypercalls to the embedding API | penguin | GPL-2.0-or-later AND LGPL-2.1-or-later | qemu_builder main (penguin's series) |
| 0005 | target/ppc: route guest hypercalls to the embedding API | penguin | GPL-2.0-or-later AND LGPL-2.1-or-later | qemu_builder main (penguin's series) |
| 0006 | target/riscv: route guest hypercalls to the embedding API | penguin | GPL-2.0-or-later | qemu_builder main (penguin's series) |
| 0007 | target/loongarch: route guest hypercalls to the embedding API | penguin | GPL-2.0-or-later | qemu_builder main (penguin's series) |
| 0008 | target/i386, hw/i386: route guest hypercalls through an I/O port | penguin | LGPL-2.1-or-later AND MIT | qemu_builder main (penguin's series) |
| 0009 | kvm: expose hypercall and port-I/O exits to the embedding API | penguin | GPL-2.0-or-later | qemu_builder main (penguin's series) |
| 0010 | system: snapshot ABI and a migratable vhost-user-vsock | penguin | GPL-2.0-or-later AND MIT | qemu_builder main (penguin's series) |
| 0011 | system: reset-request and QMP-command callbacks | penguin | LGPL-2.1-or-later AND MIT | qemu_builder main (penguin's series) |
| 0012 | hw/mips/malta: enlarge the prom env slot so the cmdline is not truncated | penguin | MIT | qemu_builder main (penguin's series) |
| 0013 | plugins: qemu_plugin_read_memory_vaddr_fault, page-in reads at a hook | penguin | GPL-2.0-or-later AND LGPL-2.1-or-later | qemu_builder workspace/pagein |
| 0014 | plugins, target/arm: a user-access window (DACR) for faulting reads | penguin | GPL-2.0-or-later AND LGPL-2.1-or-later | qemu_builder workspace/pagein |
| 0015 | plugins: faulting writes; uaccess fault index; ppc, riscv, loongarch, x86 windows | penguin | GPL-2.0-or-later AND LGPL-2.1-or-later | qemu_builder workspace/pagein |
| 0016 | plugins, kvm/x86: faulting accesses and breakpoint callbacks under KVM | penguin | GPL-2.0-or-later | qemu_builder workspace/pagein |
| 0017 | plugins: batched faulting accesses (qemu_plugin_access_memory_vaddr_fault) | penguin | GPL-2.0-or-later | qemu_builder workspace/pagein |
| 0018 | accel/tcg: translation-time address hooks and register pointers | penguin | GPL-2.0-or-later AND LGPL-2.1-or-later AND MIT | qemu_builder workspace/pagein |
| 0019 | system, target/i386, target/arm: the syscall trap | penguin | GPL-2.0-or-later AND LGPL-2.1-or-later | qemu_builder workspace/pagein |
| 0020 | plugins: address hooks, register pointers, TLB-first reads, syscall events | penguin | GPL-2.0-or-later | qemu_builder workspace/pagein |
| 0021 | i386: resume a KVM snapshot under TCG and a TCG snapshot under KVM | penguin | GPL-2.0-only AND GPL-2.0-or-later AND LGPL-2.1-or-later AND MIT | qemu_builder workspace/panda-next-kvmtcg; Patch-Set: igloo-core |
| 0022 | target/arm/kvm: guest hypercalls under arm64 KVM (SMCCC filter + mailbox doorbell) | penguin | GPL-2.0-or-later | qemu_builder workspace/panda-next-arm64kvm; from Jacques Becker's kvm_aarch64 patch |
| 0023 | target/arm, arm_gic: resume an aarch64 KVM snapshot under TCG and a TCG snapshot under KVM | penguin | GPL-2.0-or-later AND LGPL-2.1-or-later | qemu_builder workspace/panda-next-arm64kvm (UNCERTAIN: kvm/tcg handoff companion of 0021; could be new) |
| 0024 | system/cpu-timers: continue the virtual clock when an icount process loads a non-icount snapshot | new | GPL-2.0-or-later AND MIT | observe's rr spike |
| 0025 | target/i386: keep the guest TSC continuous across a clock-domain change | new | GPL-2.0-or-later | observe's rr spike |
| 0026 | accel/tcg: x-tsc-vclock, the x86 TSC from the virtual clock without icount | new | MIT | observe's rr spike |
| 0027 | system/cpus: run_on_cpu under record/replay: release the replay mutex while the VM is stopped | new | GPL-2.0-or-later AND MIT | observe's rr spike |
| 0028 | qapi: a weak default panda_handle_qmp, so the tools link on macOS | new | LGPL-2.1-or-later | macOS build fixes (panda-next-macos) |
| 0029 | replay: declare replay_mutex_locked() in system/replay.h | new | GPL-2.0-or-later | macOS build fixes (panda-next-macos) |
| 0030 | accel/tcg: forget the plugin callback's return address and flags after a longjmp | new | LGPL-2.1-or-later | review fixes to the penguin page-in/hook patches (UNCERTAIN: could count as penguin) |
| 0031 | plugins, targets: a user-access window owned by the access, not latched per vCPU | new | GPL-2.0-or-later AND LGPL-2.1-or-later | review fixes to the penguin page-in/hook patches (UNCERTAIN: could count as penguin) |
| 0032 | plugins: qemu_plugin_set_pc from a syscall entry callback must not deliver the trap again | new | GPL-2.0-or-later AND LGPL-2.1-or-later | review fixes to the penguin page-in/hook patches (UNCERTAIN: could count as penguin) |
| 0033 | i386/kvm: plugin accesses on KVM: kernel walk, declined breakpoints, full register sync | new | GPL-2.0-or-later | review fixes to the penguin page-in/hook patches (UNCERTAIN: could count as penguin) |
| 0034 | plugins: bind a CF_PCREL block to its virtual address when a plugin read it | new | GPL-2.0-or-later AND LGPL-2.1-or-later | panda-next-pcrel |
| 0035 | accel/tcg: address hooks keep CF_PCREL on outside hooked pages | new | GPL-2.0-or-later AND LGPL-2.1-or-later AND MIT | panda-next-pcrel |
| 0036 | accel/tcg: rr-ready, launch a VM so that a recording can begin later | new | MIT | panda-next rr (R1-R4) |
| 0037 | replay: write the log header first and flush the log every second | new | GPL-2.0-or-later | panda-next rr (R1-R4) |
| 0038 | replay: x-rr-begin-record and x-rr-begin-replay, recording a running VM | new | GPL-2.0-or-later AND MIT | panda-next rr (R1-R4) |
| 0039 | replay: x-rr-end-record, end a recording and keep running | new | GPL-2.0-or-later | panda-next rr (R1-R4) |
| 0040 | panda: --enable-panda builds the PANDA API and libpanda-<target> | panda-re/qemu | GPL-2.0-or-later | pandang 0001, 0003 |
| 0041 | plugins: add qemu_plugin_tb_size and qemu_plugin_tb_get_insn_by_vaddr | panda-re/qemu | GPL-2.0-or-later | pandang 0002 |
| 0042 | panda: TCG core hooks | panda-re/qemu | LGPL-2.1-or-later | pandang 0004 |
| 0043 | panda: asid_changed on x86, arm and mips | panda-re/qemu | GPL-2.0-or-later AND LGPL-2.1-or-later | pandang 0006, 0009, 0012 |
| 0044 | target/arm/kvm: PANDA callbacks see arm64 KVM hypercalls as TCG's | new | GPL-2.0-or-later | PANDA's `guest_hypercall` itself is called from the overlay (`panda_handle_guest_hypercall`), for every target |
| 0045 | panda: panda_disable_tb_chaining turns TB chaining off | new | LGPL-2.1-or-later | UNCERTAIN: re-implements classic PANDA's panda_disable_tb_chaining |
| 0046 | plugins: memory callbacks before the access | panda-re/qemu | GPL-2.0-or-later AND LGPL-2.1-or-later AND MIT | aking's before/after memory callbacks (wrapup-rebase), reworked |
| 0047 | panda: before_find_fast before each TB lookup | panda-re/qemu | LGPL-2.1-or-later | UNCERTAIN: call site where pandang had it |
| 0048 | panda: asid_changed on riscv satp writes | new | GPL-2.0-or-later |  |
| 0049 | replay: x-rr-begin-record filter ids valid for -nic netdevs | new | GPL-2.0-or-later |  |
| 0050 | replay: no frontend room while a recorded chardev read is pending | new | GPL-2.0-or-later AND MIT |  |
| 0051 | replay: x-rr-begin-record rewinds the log to the start snapshot | new | GPL-2.0-or-later |  |
| 0052 | panda: main_loop_wait callback at each main-loop iteration | new | MIT |  |
| 0053 | panda: after_loadvm callback when load_snapshot succeeds | new | MIT |  |
| 0054 | hw/block/pflash_cfi01: one post_load state handler at a time | new | LGPL-2.1-or-later | UNCERTAIN: same fix as qemu_builder workspace/fastsnap 0015 (penguin) |
| 0055 | hw/core/loader: rom_reset logs the RAM it rewrites | new | GPL-2.0-or-later |  |
| 0056 | target/arm/ptw: log hardware access flag and dirty state updates | new | GPL-2.0-or-later |  |
| 0057 | panda: block callbacks learn of a longjmp out of the block | new | LGPL-2.1-or-later |  |
| 0058 | panda: after_block_exec hook after the PC is synchronized | new | LGPL-2.1-or-later |  |
| 0059 | vhost: don't turn dirty logging on in a device that can't log | new | GPL-2.0-or-later |  |
| 0060 | panda: before_loadvm hook before qemu_loadvm_state loads RAM | new | MIT |  |
| 0061 | accel/tcg: cpu_exec_step_atomic runs in an RCU read-side critical section | new | LGPL-2.1-or-later |  |
| 0062 | target/arm: a snapshot loads across -icount on/off (PMCEID0's INST_RETIRED bit) | new | GPL-2.0-or-later |  |
| 0063 | target/riscv: log hardware A/D page-table updates as dirty | new | GPL-2.0-or-later |  |
| 0064 | plugins: keep the access direction clear of the MemOpIdx in meminfo | new | GPL-2.0-or-later |  |
| 0065 | replay: the replay mutex pairs on its holder, not on replay_mode | new | GPL-2.0-or-later |  |
| 0066 | accel/tcg: rr vCPU loop takes the replay mutex if replay started under it | new | GPL-2.0-or-later AND MIT |  |
| 0067 | replay: the replay vmstate registers once and saves with no log open; a second begin works | new | GPL-2.0-or-later AND MIT |  |
| 0068 | module: load panda modules by path, checked against their target and a panda ABI hash | new | GPL-2.0-only AND GPL-2.0-or-later | from an external-board probe that loaded a board as a .so |
| 0069 | vl: -M PATH[:NAME] and -module PATH load panda modules | new | GPL-2.0-or-later AND MIT | from an external-board probe that loaded a board as a .so |
| 0070 | hw/core: build the configurable machine and its QAPI schema | new | GPL-2.0-or-later |  |
| 0071 | replay: a snapshot load judges its virtual timers at the loaded clock | new | GPL-2.0-or-later AND MIT |  |
| 0072 | replay: mark the begin-record start snapshot; refuse loads while recording | new | GPL-2.0-or-later AND MIT |  |
| 0073 | physmem: size a resizeable RAM block's maximum independently of the host page size | new | LGPL-2.1-or-later |  |
| 0074 | block/qcow2: drop the active VM state before a savevm writes it | new | MIT |  |
| 0075 | system/cpu-timers: a snapshot load resets the ticks' monotonic clamp | new | MIT |  |
| 0076 | panda: link a plugin interface per target against its engine | new | GPL-2.0-or-later |  |
| 0077 | target/riscv: a version 11 cpu state still loads | new | GPL-2.0-or-later | QEMU 11.1.2 raised the riscv cpu vmstate minimum to 12 without changing its fields |
| 0078 | hw/block/pflash: log storage writes in the dirty bitmap | new | LGPL-2.1-or-later |  |
| 0079 | migration/vmstate: skip per-field vmdesc bookkeeping when there is no vmdesc | penguin | GPL-2.0-or-later | qemu_builder workspace/fastsnap2 (5170d14) patch 0016; no third-party code (fastsnap's adopted qemu-libafl-bridge files, device-save.c and channel-buffer-writeback.c, are not taken) |
| 0080 | migration/qemu-file: inline the in-buffer case of the byte reader | penguin | MIT | qemu_builder workspace/fastsnap2 (5170d14) patch 0017; no third-party code |
| 0081 | accel/tcg: no PANDA or hook calls in the CPU loop while nothing uses them | new | GPL-2.0-or-later AND LGPL-2.1-or-later AND MIT | idle-cost fixes: chaining in tcg_cflags, gated loop calls, CF_HOOKS |
| 0082 | plugins: emit block completion at outgoing edges | new | GPL-2.0-or-later AND LGPL-2.1-or-later | normal-completion TCG exits, no deferred PANDA block bookkeeping |
| 0083 | replay: guard guest state against analysis mutations | new | GPL-2.0-or-later | observer-only RR; reject unlogged analysis effects |
| 0084 | replay: coalesce repeated schedules of a pending BH | new | GPL-2.0-or-later | match ordinary BH pending semantics; retain self-reschedules |
| 0085 | system: cancel transient analysis before restore and reset | new | GPL-2.0-or-later AND MIT | abandon host in-flight state independently of load success |
| 0086 | system: choose startup capabilities with -capabilities | new | GPL-2.0-or-later AND MIT | record and taint, none by default; sealed by an arity-aware prepass before option, module and plugin side effects; embedding handshake |
| 0087 | accel/tcg: the record capability launches a recordable machine | new | GPL-2.0-or-later AND MIT | record turns rr-ready on; startup refuses arguments that can't be recorded (accelerator, thread=multi, vCPUs, replay blockers, vhost) |
| 0088 | replay: recording needs the record capability | new | GPL-2.0-or-later | x-rr-begin-record and -icount rr=record check the capability and the replay table |
| 0089 | replay: consult the replay table when replay starts | new | GPL-2.0-or-later | one table of what replay refuses, takes from the log or allows (replay-conflicts.c) |
| 0090 | replay: serialize deferred analysis RAM writes as ordered async events | new | GPL-2.0-or-later | bounded RAM-only effects, producer-free replay, versioned ND transport |
| 0091 | replay: stub analysis register effects without TCG | new | GPL-2.0-or-later | no-TCG linkage for the register effect request |
| 0092 | replay: log analysis guest writes at their instruction | new | GPL-2.0-or-later | synchronous guest-write event (hypercall sites first); hypercall instructions start I/O |
| 0093 | tcg: taint shadow pass hooks | new | GPL-2.0-or-later AND LGPL-2.1-or-later AND MIT | CF_TAINT pass call site, shadow TLB hooks, device-write clear, reports from memory-writing helpers (MOPS, DC ZVA, cbo.zero), Arm user-bank register helpers, MIPS partial-word stores and ll/lld, CF_TAINT_CHECK (a variant switch leaves the TB, so variants never chain), taint refused without TCG, liveness_pass_2 temps only for the indirect globals a TB uses; gated by the taint capability |
| 0094 | migration/savevm: reset load_section_id at the start of qemu_loadvm_state | new | MIT | a second load matched part/end sections by the previous stream's ids (pseries rr begin with blkreplay); not taint-specific |
| 0095 | target/mips: move the Random register's generator state into CPUMIPSState | new | GPL-2.0-or-later AND LGPL-2.1-or-later | static LCG state made restored guests pick different TLB slots; MIPS rr diverged ~1M insns in; not taint-specific |
| 0096 | target/loongarch: migrate the constant timer | new | GPL-2.0-or-later | the timer's QEMUTimer, and the CPU's halted and interrupt_request (dc->vmsd skips vmstate_cpu_common), were not in vmstate, so a loaded guest idles forever; not taint-specific |
| 0097 | target/ppc: rebuild BookE/40x exception vectors on load | new | GPL-2.0-or-later | fixes ppce500 savevm/loadvm (NIP 0 at the first interrupt); necessary but not sufficient for ppc32 rr, which passes together with 0098; not taint-specific |
| 0098 | hw/intc/openpic: restore the CPUs' external proxy mode on load | new | GPL-2.0-or-later | env->mpic_proxy was set only by a GCR write and not re-derived on load, so a loaded e500 guest in proxy mode got external interrupts never acknowledged (stuck in its handler); with 0097 ppc32 rr passes; not taint-specific |
| 0099 | hw/pci-host/ppce500: rebuild the PCI windows on load | new | GPL-2.0-or-later | the outbound/inbound window aliases were built only on guest register writes, so a -loadvm'd ppce500 guest's PCI BARs were unreachable; not taint-specific |
| 0100 | hw/pci-host/ppce500: migrate the host bridge's config space | new | GPL-2.0-or-later | the host bridge had no vmsd, so BAR0 (CCSR in PCI space, where MSIs reach MSIIR) was unassigned after any load and every MSI was lost (ppc32 virtio-blk hung on its first request); with 0099 tests/busybox.sh powerpc passes; not taint-specific |
| 0101 | monitor: info panda-events lists the PANDA event registry | new | GPL-2.0-or-later | the info command for the event registry (panda/src/events-hmp.c has the handler) |
| 0102 | target: system-call pairing sites | new | GPL-2.0-or-later AND LGPL-2.1-or-later | the trap and return-to-user sites of the engine's declared-ABI system-call pairing (panda/src/syscall-pair.c) |
| 0103 | accel/tcg, target/arm: take SVC, UNDEF and aborts to EL1 without the BQL | new | GPL-2.0-or-later AND LGPL-2.1-or-later | an optional TCGCPUOps.exception_bql_free; on Arm, SVC/UNDEF/aborts from EL0/EL1 to EL1 and the exception returns skip the BQL while every EL change hook is idle (PMU: no counter enabled; GICv3: EL0/EL1 only), so AArch64 guest system calls scale with vCPUs under MTTCG |
| 0104 | accel/tcg: clear a lone CPU_INTERRUPT_EXITTB without the BQL | new | LGPL-2.1-or-later | cpu_handle_interrupt took the BQL only to clear the TB exit request that Arm exception entries and PowerPC rfi set, once per system call once delivery is BQL-free; cleared atomically when it is the only bit, outside record/replay |
| 0105 | target/ppc: take system calls from problem state without the BQL | new | LGPL-2.1-or-later AND MIT | sc/scv from problem state on BookE and Book3S 64-bit through TCGCPUOps.exception_bql_free (0103); ppc_maybe_interrupt and cpu_interrupt_exittb skip the BQL when they have nothing to do or act on the own vCPU, so PowerPC guest system calls scale with vCPUs under MTTCG |
| 0106 | target/mips: update CP0 Cause atomically | new | GPL-2.0-or-later AND LGPL-2.1-or-later AND MIT | CP0 Cause holds both the vCPU's exception bits and the interrupt lines that devices set under the BQL, while mtc0 Cause/Compare and a timer expiry seen by mfc0 Count write it on the vCPU without the BQL; every update becomes an atomic read-modify-write of its own bits, so neither side loses the other's (a lost IP bit is a lost interrupt) |
| 0107 | target/riscv: take ECALL from U-mode and page faults to S-mode without the BQL | new | GPL-2.0-or-later | TCGCPUOps.exception_bql_free (0103) on RISC-V: an ECALL from U-mode, illegal instructions and instruction/load/store page faults taken to S-mode with V=0 are delivered without the BQL (the hart's own state only, as sret writes it); everything else keeps it |
| 0108 | target/loongarch: take SYSCALL and page faults without the BQL | new | GPL-2.0-or-later | TCGCPUOps.exception_bql_free (0103) on LoongArch: SYSCALL, page faults, INE/IPE, FP/LSX/LASX-disabled and FPE are delivered without the BQL (own CSRs only, as ertn writes them; ESTAT's IS bits change only on the vCPU's thread under TCG); interrupts, DBP, BRK, address and bound errors keep it |
| 0109 | target/i386: deliver INT 0x80 from user mode without the BQL | new | LGPL-2.1-or-later | TCGCPUOps.exception_bql_free (0103) on x86: INT 0x80 from CPL 3 in protected mode, outside SVM guest mode and SMM, is delivered without the BQL (own state and guest memory, as the SYSCALL/SYSENTER helpers); every other vector and exception keeps it |
| 0110 | target: translate for debug as the guest kernel sees an address | new | GPL-2.0-or-later AND LGPL-2.1-or-later | SysemuCPUOps.translate_for_debug_kernel / cpu_translate_for_debug_kernel(): the debug walk in the supervisor's regime without the checks that depend on privilege, changing no CPU state (Arm EL0 regimes, RISC-V S+SUM, MIPS kernel mode, PowerPC Book3S/BookE 2.06, LoongArch PLV0); PowerPC radix and BookE 2.06 take a translation's privilege from its mmu_idx; x86_cpu_translate_for_debug_cr3() walks a given root |
| 0111 | plugins: report helper-filled memory to memory callbacks | new | GPL-2.0-or-later AND LGPL-2.1-or-later | qemu_plugin_mem_fill(): AArch64 DC ZVA and MOPS SET*, PowerPC dcbz and RISC-V cbo.zero fill guest memory through a host pointer, which plugin memory callbacks did not see. With callbacks on the instruction the range is written in aligned pieces of up to 8 bytes, each reported as a store (before and after phases); without them it is upstream's memset. Not upstream as of 11.1.2 or master (2026-11). |
| 0112 | replay: stop when the instruction run to raise a recorded exception completes | new | GPL-2.0-or-later AND LGPL-2.1-or-later | the one-instruction TB without CF_USE_ICOUNT that replay runs to raise the exception the log has next must fault; if it completes, replay_exception_missing() reports the divergence (instruction count and pc) through replay_sync_error() instead of running on one instruction past the log |
| 0113 | target/arm: don't drive the timer lines while loading the CPU's state | new | GPL-2.0-or-later | fixes 0023: cpu_post_load() recomputes the EL1 generic timers on every aarch64 TCG load (virt-count subsection) and drove their output lines into the GIC before the GIC's section loaded, clearing the CPU's restored IRQ line; a snapshot taken with the virtual timer fired but not yet taken then hung in WFI after loadvm. Now it only re-arms the timers (arm_gt_rearm_el1_timers()); the existing resync at VM start drives the lines |
| 0114 | plugins: let the embedding emit its own ops at TB entry | new | GPL-2.0-or-later | qemu_plugin_register_vcpu_tb_exec_gen(): a function called at translation at the TB entry injection point emits TCG ops of its own (block coverage appends the pc to a per-vCPU buffer inline, with a helper call only when the buffer is full) |
| 0115 | panda: asid_changed on loongarch CSR.ASID writes | new | GPL-2.0-or-later |  |
| 0116 | replay: stop when a refused exception can never be replayed | new | GPL-2.0-or-later AND LGPL-2.1-or-later | replay refuses an exception the guest raised when the log's next event is not it, and the exception stays pending, so no instruction can run; if the log still wants instructions first, replay_exception_refused() reports the divergence (instruction count, exception, pc, instructions left) through replay_sync_error() after 100 refusals at the same instruction count and pc, instead of spinning forever; the other direction from 0112 |
| 0117 | replay: x-rr-begin-record refuses a writable disk not behind blkreplay | new | GPL-2.0-or-later | such a disk's I/O is not in the log, so the recording could not be replayed; x-rr-begin-record refuses to start (before it changes anything) and names each disk; pflash (synchronous I/O) and read-only disks are allowed; x-rr-begin-replay still only reports them |
| 0118 | plugins: load cpu_index at run time when vCPUs share TBs | new | GPL-2.0-or-later | gen_cpu_index() keeps the translating vCPU's cpu_index as a constant only when the TB cannot run on another vCPU (user mode, or a system machine with smp.max_cpus == 1); round-robin TCG with several vCPUs (thread=single, icount, targets without MTTCG) loads cpu_index from CPUState, so plugin callbacks get the running vCPU. Single-vCPU and MTTCG code is unchanged |
| 0119 | hw/intc/mips_gic: re-evaluate the compare pin on VP mask and map writes | new | GPL-2.0-or-later | the local compare reaches its CPU pin as VP_PEND & VP_MASK, but the pin was recomputed only when the compare fired or was written: a compare that expired while masked was delivered one 32-bit counter wrap after VP_SMASK (about 43 s at 100 MHz; soft lockups as an SMP Linux guest brings up its CPUs), VP_RMASK left it driving the pin and VP_COMPARE_MAP left it on the old pin. Not upstream as of 11.1.2 or master (2026-11) |
| 0120 | accel/tcg: x-tsc-vclock keeps the TSC's value and rate across a snapshot load | new | MIT | Fixes 0026/0036: a snapshot taken without x-tsc-vclock (host-cycle TSC) loaded into an rr-ready VM moved the TSC back and slowed it to 1 GHz; the guest clock stood still for minutes. Vclock and icount ticks run at the host counter's rate measured at startup and migrated in timer/vclock-tsc (a snapshot without it: 1 tick/ns with icount state, else the host rate); the TSC value is kept from env->tsc on load. Without x-tsc-vclock the ticks do not change, and x-rr-begin-replay refuses a recording whose start snapshot names a rate. The startup measurement is 64-bit and falls back to 1 GHz outside 1 MHz..10 GHz |
| 0121 | plugins: let the embedding emit block instrumentation without the plugin path | new | GPL-2.0-or-later | PluginBlockGen: translator_loop asks the embedding at each translation which sites it wants (entry, end), and plugin_gen_block_inject() emits its ops at the TB's entry and outgoing edges, placed as plugin_gen_inject() places 0082's entry and end callbacks (direct-exit move, indirect-link end point, CF_PCREL address store), without QEMU_PLUGIN_EV_VCPU_TB_TRANS; block callbacks alone never turn on the plugin translation path |
| 0122 | accel/tcg, target/arm, target/i386: serve injection sessions between blocks | new | GPL-2.0-or-later | injection sessions (src/panda/src/inject.c) |
| 0123 | target/arm: debug accesses ignore a no-access domain | new | GPL-2.0-or-later | a short-descriptor debug walk (get_phys_addr_v5/v6 with ptw->in_debug) took a domain fault for a "no access" or reserved domain before reading the page permissions, which a debug access does not check: kernels built with CONFIG_CPU_SW_DOMAIN_PAN keep the user domain "no access" while they run, so every debug read or write of a user address from kernel mode failed. Such a domain is walked as a client one for debug walks only. Not upstream as of 11.1.2 |
| 0124 | target/riscv: debug accesses from S-mode read user pages | new | GPL-2.0-or-later | riscv_cpu_translate_for_debug walked with the CPU's current MMU index, which in S-mode (and VS-mode) carries sstatus.SUM: kernels keep SUM clear except inside their user-copy routines, so every debug read or write of a user page from kernel mode failed. A debug walk takes an S-mode index as if SUM were set (MMUIdx_S_SUM, two-stage bit kept); supervisor pages translate the same. Not upstream as of 11.1.2 |
| 0125 | target/i386/kvm: leave the vCPU's state in KVM for an unwanted hypercall | new | GPL-2.0-or-later | The x86 port-0x88 exit (0009) asks panda_guest_hypercall_wanted() before it reads the vCPU's state, as arm64 KVM does (0022): with nobody to answer or observe the call the state stays in KVM, saving some 18 ioctls |
| 0126 | target/i386/kvm: write back only what a hypercall's handler changed | new | GPL-2.0-or-later | After an x86 hypercall's handler, env and CR8 are compared with a copy from before it: if nothing past RFLAGS changed, KVM_SET_REGS alone writes the vCPU back. Any other change, an already dirty vCPU or a pending exception takes the full put |
| 0127 | replay: a snapshot of a recording or replay loads in a live VM | new | GPL-2.0-or-later | every snapshot load registers the "replay" section, so a snapshot saved while recording or replaying loads in a process that does neither, which drops the log position; live VMs do not save the section. Starting a recording resets the whole replay state: a block request counter left from an earlier recording (or loaded with such a snapshot) made the new recording's replay wait for a request id that never came |
| 0128 | replay: save and load snapshots in the middle of a recording or replay | new | GPL-2.0-or-later | savevm in a replay hung in blkreplay (its own requests waited for log events that a stopped VM never reaches) and in a recording put its clock reads in the log. replay_seek hung the same way on the loaded vmstate's flush. Both run outside the log; a save is refused while a guest block request is in flight (the nodes' counters, not only the queued completions), checked with the VM stopped |
| 0129 | accel/tcg: the instruction count at an instruction inside a block | new | GPL-2.0-or-later AND LGPL-2.1-or-later | cpu_unwind_icount() and icount_peek_raw(): the count of the instructions completed before the one a host return address belongs to, without settling the counter; rr_get_guest_instr_count_external() uses them, where icount_get_raw() exits ("Bad icount read") before a block's last instruction |
| 0130 | hw/net/virtio-net: do not announce after a load inside a replay | new | GPL-2.0-or-later | a load arms a timer that makes the guest announce itself; in a load that goes back to a point of a replay (replay_seek) the log has no such timer and the replay stopped. Snapshots saved while recording or replaying carry the announce timer's state and a load while replaying restores it; every other load is as upstream |
| 0131 | replay: go back only to snapshots of the same recording | new | GPL-2.0-or-later | replay_seek and reverse debugging took the nearest snapshot of any recording in the image. A snapshot saved while recording or replaying names its recording (when its start snapshot was saved) in the qcow2 snapshot table's extra data, and a seek takes only the recording's own |
| 0132 | system/cpu-timers: measure the host's TSC rate on request | new | GPL-2.0-or-later | x-tsc-vclock's measurement as a function, so that a machine without it can tell whether a loaded snapshot's TSC rate is this host's (panda_loaded_tsc_khz_lost()) |
