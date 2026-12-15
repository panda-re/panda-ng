Plugin: linux_task
===========

Summary
-------

`linux_task` is the engine's task locator (`panda/task-locator.h`) for Linux guests: it says where a Linux kernel keeps the task that runs on a vCPU, without a kernel profile.

* **The task key**, per target, that the engine's system-call pairing reads at each user/kernel boundary ([docs/design/syscall-pairing.md](../../docs/design/syscall-pairing.md)): x86_64, the per-CPU top-of-stack word at an offset from `KERNEL_GS_BASE`, decoded from the entry code at `LSTAR`; i386, the TSS's `sp1` (`sp0` before 4.19); ppc64, the PACA's `kstack`, its offset decoded from the system call entry; mips, `kernelsp[cpu]`, its address, index register and shift decoded from the exception entry code (a uniprocessor kernel's single `kernelsp` is used only when the same exception entry then sets `$28` with the kernel's `_THREAD_MASK` within 64 instructions); loongarch64, the per-CPU `kernelsp` at the per-CPU offset in CSR KS3 (`PERCPU_BASE_KS`), its address decoded from `handle_syscall` and the exception entries (`pcalau12i`/`addi.d` on 6.3 and later, `la.abs` before); aarch64 `SP_EL1`, arm `SP_svc`, riscv64 and riscv32 `sscratch` and ppc `SPRG3` (registers).
* **The running task** (`panda_task_current`), in any mode, on mips and loongarch64: the task's `thread_info`, `kernelsp[cpu]` masked with `_THREAD_MASK` (mips), or the `THREAD_SIZE` block (16 KiB, read from `handle_syscall`) below the CPU's `kernelsp` (loongarch64). Its first member is the `task_struct`. On the other targets `panda_task_current` returns 0.

It registers only when the OS given with `-os` is Linux. With any other OS, or none, it prints one line and does not load.

Registering costs nothing: the ppc64, mips and loongarch64 keys scan the kernel's text (physical 0-64 MiB) at their first use, once per run whoever asks. A scan that found nothing (the kernel was not in memory yet) is repeated on the 1st, 2nd, 4th, ... later query. Nothing runs per block.

`syscalls2` (Linux) and `osi_linux` (mips) load it themselves. Load it before anything that declares system-call ABIs: the engine takes the key when the first ABI is declared.

Arguments
---------

None.

Dependencies
------------

None.

APIs and Callbacks
------------------

The engine's `panda_task_current(cpu)` and `panda_task_locator_name()` (`panda/task-locator.h`), and:

```C
// The kernel text scans run so far (ppc64, mips and loongarch64; 0 or 1 in a run whose kernel was found)
uint64_t linux_task_scans(void);
```

Example
-------

```python
panda.load_plugin("linux_task")
...
thread_info = panda.libpanda.panda_task_current(cpu)   # mips; 0 elsewhere
```
