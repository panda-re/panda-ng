# KVM

Under KVM the guest runs on the host CPU at native speed, so it boots and reaches an interesting
state in seconds rather than minutes. The analysis features that instrument guest code need TCG.
A common pattern is to get the guest where you want it under KVM, snapshot it, and analyse from
there under TCG.

KVM support is **experimental**: no CI runner has KVM yet, and what is described here was
checked by hand.

## Running under KVM

KVM runs guests of the host's architecture, x86_64 or aarch64, and needs access to `/dev/kvm`.
From pandare2, pass `accel="kvm"`. The constructor checks that KVM can run the guest (an x86_64 or
aarch64 guest on a host of the same arch, with `/dev/kvm` readable and writable) and raises
`ValueError` saying what is missing; `capabilities=["record"]` or `["taint"]`, or an `-accel` in
`extra_args`, next to it raises
too. (`extra_args=["-accel", "kvm"]`, the way to ask before `accel=`, still works, with a
`DeprecationWarning`.) This is `tests/fastrestore_guards.py` checking that fast restore refuses
under KVM:

```python
--8<-- "tests/fastrestore_guards.py:kvm"
```

What works under KVM:

- the guest, at native speed;
- [guest hypercalls](#hypercalls): `@panda.hypercall`, the `guest_hypercall` and
  `after_guest_hypercall` callbacks, and the embedding API's consumer (for tools built on the engine);
- QEMU snapshots (`savevm`, `loadvm`) and the monitor (`run_monitor_cmd`);
- for tools built on the engine: hardware breakpoints (`qemu_plugin_hw_breakpoint_insert`,
  `qemu_plugin_register_vcpu_bp_cb`) and plugin memory accesses that page in what the guest
  hasn't touched (x86_64), see the [features page](../features.md#kvm).

What needs TCG:

- PANDA callbacks (block, instruction, memory and the rest): all but `main_loop_wait`,
  `after_machine_init`, `after_loadvm` and the two hypercall callbacks. On a `Panda(accel="kvm")` their
  decorators, `hook` and `hypersyscall` raise `NotImplementedError`;
- [record and replay](record-replay.md): `record` and `run_replay` raise `NotImplementedError`;
- [fast restore](snapshots.md#fast-restore): `panda_fast_snap` and `panda_fast_restore` return -1
  under KVM.

## Hypercalls

A handler is written the same way for both accelerators: it runs on the vCPU's thread with the guest's
registers and memory as they were at the hypercall, and what it writes, the return register or any
other, is there when the guest goes on. An embedding-API consumer is asked first, then the handlers.
`tests/hypercall_accel.py` runs the same handlers under both on x86_64. What differs under KVM:

- a hypercall leaves the guest and copies the vCPU's registers out and back, which takes much longer
  than under TCG: tens of microseconds on the x86_64 host it was measured on (itself a virtual machine),
  against less than one. On x86_64 a call nobody wants costs little more than the exit, and a handler
  that changes only general registers costs about a third less than one that changes others;
- on x86_64 a handler runs without QEMU's big lock, and with several vCPUs several run at once, as on
  the other architectures under multi-threaded TCG (Python handlers still take turns, at the GIL);
- on arm64 the hypercall instruction is undefined on real CPUs, so the guest's kernel has to forward it
  (penguin's kernels do; the host needs Linux 6.4 or later). The handler then runs inside that
  forwarding: the PC, the stack pointer and the exception level are the kernel's, and of the
  registers it writes the program gets back x0 to x5 and x8. This path has not been tested on a guest;
- there is no record/replay, so `mutates=` changes nothing.

## Moving a guest between KVM and TCG

!!! warning "Experimental"
    No test in this repository covers this yet. It was verified by hand, in both directions,
    with a trial harness that isn't in the repository.

Save the running VM under one accelerator and load it under the other, with QEMU's
`savevm`/`loadvm` (the snapshot is stored in the qcow2 image) or by migrating to a file
(`migrate file:PATH` in the monitor, `-incoming file:PATH` on the loading side). The direction
doesn't matter: KVM to TCG to analyse, or TCG to KVM to run on fast.

The two sides must describe the same machine:

| | KVM side | TCG side |
|---|---|---|
| accelerator | `accel="kvm"` (`-accel kvm`) | `accel="tcg"`, the default |
| CPU, x86_64 | `-cpu host` | the default `-cpu` |
| CPU, aarch64 | `-cpu host` | the host's CPU as a named model, e.g. on a Pi 5 `-cpu cortex-a76,cntfrq=54000000` |
| machine, aarch64 | `-M virt,gic-version=2` | `-M virt,gic-version=2` |
| devices | the same `-nic` (e.g. `-nic none`), disks and memory | the same |

- The CPU model must match. `-cpu max` on the TCG side loads, but the guest panics after the load.
- On aarch64, `cntfrq=` gives the TCG CPU the KVM host's counter frequency (54 MHz on a Pi 5).
  Patch 0023's description also asks for `kvm-steal-time=off` on the KVM side
  (`-cpu host,kvm-steal-time=off`).
- The device set must match. An engine built with user networking adds a slirp NIC section to
  the saved state, so pass the same `-nic` on both sides, e.g. `-nic none`.
- Moving between hosts with different page sizes, such as a Pi 5 (16K pages) and an x86_64
  host (4K pages), needs engine patch 0073, which is in this series.

The engine patches this rests on are 0021 (x86), 0023 (aarch64 CPU and GIC) and 0073 (page
sizes); see the [features page](../features.md#kvm-tcg) and the
[patch list](../reference/patches.md).
