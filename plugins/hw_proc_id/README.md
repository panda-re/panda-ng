Plugin: `HW_PROC_ID`
===========

Summary
-------
A process identifier without OS introspection, through a single API on every architecture. It is now a shim over the engine's `panda_current_task_id` (`panda/task-locator.h`) and kept for plugins that call it.

`panda_current_task_id` is the registered task locator's current task when the locator has one, else `panda_current_asid()`. On Linux MIPS guests with the `linux_task` locator loaded, it is the running task's `thread_info`, read on demand from `kernelsp[cpu]`. Elsewhere, and with no locator, it is the ASID; on MIPS that is the hardware ASID, which the kernel recycles. Like an ASID, a task's value can be reused after the task exits.

Earlier versions cached MIPS `$28` from a callback on every block. `$28` holds the current task only by Linux's convention (on other MIPS operating systems it is the small-data `$gp`), so that was Linux-specific, and it cost a callback per block. The plugin now registers no callback.

Alternatives
------------
* `panda_current_task_id` directly, without this plugin (pandare2's `Panda.get_id` and `syscalls2` use it);
* for an address-space identifier, `panda_current_asid`;
* for a process, the osi process key: `osi_isf_current_process_key` (the pid and the start time).

Arguments
---------
None

Dependencies
------------
None. On Linux MIPS, load `linux_task` (syscalls2 and osi_linux load it) for the task rather than the ASID.

APIs and Callbacks
------------------

`target_ulong get_id(CPUState *cpu)`: `panda_current_task_id(cpu)`.

`bool id_is_initialized(void)`: always true: `get_id` answers at once (the ASID until a locator knows the task).

Example
-------
